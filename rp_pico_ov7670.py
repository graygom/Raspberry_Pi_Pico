#
# TITLE: RP-pico WH web server + OV7670
# AUTHOR: Hyunseung Yoo
# PURPOSE:
# REVISION:
# REFERENCE: Google Gemini 4 hydrogen (high)
#


# ov_pio_bus.py - RP2040 PIO + Hardware DMA Engine (Zero Byte-Slip Version)

import rp2
import time
from machine import Pin
import gc
import network
import socket
import struct

PIO0_RXF2_ADDR = 0x50200028  # PIO0 State Machine 2 RX FIFO register
DREQ_PIO0_RX2 = 6            # RP2040 DREQ number for PIO0 SM2 RX


@rp2.asm_pio(set_init=rp2.PIO.OUT_LOW)
def pio_xclk():
    set(pins, 1)
    set(pins, 0)


@rp2.asm_pio(
    out_init=rp2.PIO.OUT_LOW,
    set_init=rp2.PIO.OUT_LOW,
    sideset_init=rp2.PIO.OUT_LOW,
    side_pindir=True,
    out_shiftdir=rp2.PIO.SHIFT_LEFT,
    in_shiftdir=rp2.PIO.SHIFT_LEFT,
)
def pio_sccb():
    # Open-drain convention: pindir=1 drives LOW (0), pindir=0 releases HIGH (1)
    pull(block).side(0)          # Read (num_bytes - 1); SIOC released HIGH
    mov(y, osr).side(0)          # Y = byte counter
    set(pindirs, 1).side(0) [3]  # START condition: SIOD LOW while SIOC HIGH

    label("byte_loop")
    pull(block).side(1)          # SIOC LOW; fetch next inverted 9-bit frame
    set(x, 8).side(1)            # 8 data bits + 1 ACK/NA/Don't-Care bit

    label("bit_loop")
    out(pindirs, 1).side(1) [3]  # Drive or release SIOD while SIOC is LOW
    nop().side(0) [1]            # SIOC HIGH
    in_(pins, 1).side(0) [1]     # Sample SIOD while SIOC is HIGH
    jmp(x_dec, "bit_loop").side(1)

    push(block).side(1)          # Push 9 sampled bits to RX FIFO
    jmp(y_dec, "byte_loop").side(1)

    set(pindirs, 1).side(1) [3]  # Prepare STOP: SIOD LOW while SIOC LOW
    nop().side(0) [3]            # SIOC HIGH
    set(pindirs, 0).side(0) [3]  # STOP condition: SIOD HIGH while SIOC HIGH


def make_dvp_capture_program(vsync_pin, href_pin, pclk_pin):
    @rp2.asm_pio(
        in_shiftdir=rp2.PIO.SHIFT_RIGHT,
        autopush=True,
        push_thresh=32,
        fifo_join=rp2.PIO.JOIN_RX,  # 8-word (32-byte) RX FIFO buffer
    )
    def pio_dvp_capture():
        wait(0, gpio, vsync_pin) [3]  # Wait for vertical blanking pulse (VSYNC=0)
        wait(1, gpio, vsync_pin) [3]  # Arm on rising edge of active frame (VSYNC=1)
        label("pixel_loop")
        wait(1, gpio, href_pin)       # Wait for active line (HREF=1)
        wait(1, gpio, pclk_pin) [7]   # Wait for PCLK rising edge + 64ns ringing filter
        in_(pins, 8)                  # Sample D0..D7 at flat center of PCLK HIGH
        wait(0, gpio, pclk_pin) [7]   # Wait for PCLK falling edge + 64ns ringing filter
        jmp("pixel_loop")

    return pio_dvp_capture


class OmniVisionPIO:
    def __init__(
        self,
        sccb_addr,
        d0_pin=0,
        vsync_pin=8,
        href_pin=9,
        pclk_pin=10,
        xclk_pin=11,
        siod_pin=12,
        sioc_pin=13,
        reset_pin=14,
        xclk_sm_freq=31_250_000,  # Exact 125MHz/4 divisor -> 15.625 MHz jitter-free XCLK
    ):
        self.sccb_addr = sccb_addr
        self.vsync = Pin(vsync_pin, Pin.IN)
        self.href = Pin(href_pin, Pin.IN)
        self.pclk = Pin(pclk_pin, Pin.IN)

        for i in range(8):
            Pin(d0_pin + i, Pin.IN)

        self.reset_io = Pin(reset_pin, Pin.OUT, value=1)

        # SM0: 15.625 MHz XCLK generator
        self.sm_xclk = rp2.StateMachine(
            0, pio_xclk, freq=xclk_sm_freq, set_base=Pin(xclk_pin)
        )
        self.sm_xclk.active(1)

        # SM1: Open-drain SCCB master (~44 kHz SIOC)
        siod = Pin(siod_pin, Pin.IN, Pin.PULL_UP)
        sioc = Pin(sioc_pin, Pin.IN, Pin.PULL_UP)
        self.sm_sccb = rp2.StateMachine(
            1,
            pio_sccb,
            freq=400_000,
            out_base=siod,
            set_base=siod,
            in_base=siod,
            sideset_base=sioc,
        )
        self.sm_sccb.active(1)

        # SM2: 8-bit parallel DVP capture
        dvp_prog = make_dvp_capture_program(vsync_pin, href_pin, pclk_pin)
        self.sm_dvp = rp2.StateMachine(
            2, dvp_prog, freq=125_000_000, in_base=Pin(d0_pin)
        )

    def hw_reset(self):
        self.reset_io.value(0)
        time.sleep_ms(20)
        self.reset_io.value(1)
        time.sleep_ms(50)

    def _sccb_transfer(self, byte_ack_pairs):
        self.sm_sccb.put(len(byte_ack_pairs) - 1)
        results = []
        for val, ack_bit in byte_ack_pairs:
            inv_byte = (~val) & 0xFF
            inv_ack = 1 - (ack_bit & 0x01)
            word = (inv_byte << 24) | (inv_ack << 23)
            self.sm_sccb.put(word)
            results.append(self.sm_sccb.get())
        return results

    def write_reg(self, reg, val):
        self._sccb_transfer([
            ((self.sccb_addr << 1) | 0, 1),
            (reg & 0xFF, 1),
            (val & 0xFF, 1),
        ])

    def read_reg(self, reg):
        self._sccb_transfer([
            ((self.sccb_addr << 1) | 0, 1),
            (reg & 0xFF, 1),
        ])
        rx = self._sccb_transfer([
            ((self.sccb_addr << 1) | 1, 1),
            (0xFF, 1),
        ])
        return (rx[1] >> 1) & 0xFF

    def write_table(self, reg_list):
        for reg, val in reg_list:
            if reg == 0xFF and val == 0xFF:
                time.sleep_ms(20)
            else:
                self.write_reg(reg, val)

    def capture_rgb565(self, width, height, timeout_ms=1500):
        """Captures an exact (width * height * 2) byte RGB565 frame using hardware DMA."""
        total_words = (width * height * 2) // 4
        buf = bytearray(total_words * 4)

        self.sm_dvp.active(0)
        self.sm_dvp.restart()
        while self.sm_dvp.rx_fifo():
            self.sm_dvp.get()

        dma = rp2.DMA()
        ctrl = dma.pack_ctrl(
            size=2,          # 32-bit word transfers
            inc_read=False,  # Fixed PIO0_RXF2 source address
            inc_write=True,  # Increment destination pointer in bytearray
            treq_sel=DREQ_PIO0_RX2,
        )
        dma.config(
            read=PIO0_RXF2_ADDR,
            write=buf,
            count=total_words,
            ctrl=ctrl,
            trigger=True,
        )
        self.sm_dvp.active(1)

        start = time.ticks_ms()
        while dma.active():
            if time.ticks_diff(time.ticks_ms(), start) > timeout_ms:
                dma.abort()
                dma.close()
                self.sm_dvp.active(0)
                raise RuntimeError("DVP capture timeout: check VSYNC/HREF/PCLK pins")

        dma.close()
        self.sm_dvp.active(0)
        return buf
    
    
    
# ov7670_pico.py - Verified OV7670 QQVGA (160x120) RGB565 Register Set

OV7670_QQVGA_RGB565 = [
    (0x12, 0x80),  # COM7: SCCB system reset
    (0xFF, 0xFF),  # Delay 20 ms
    (0x12, 0x04),  # COM7: RGB output
    (0x40, 0xD0),  # COM15: Full 00-FF range + RGB565
    (0x3A, 0x04),  # TSLB: Normal byte order
    (0x3D, 0xC8),  # COM13: Gamma enable + UV auto-adjust

    # Clock & Sync Gating: 15.625 MHz XCLK -> /2 -> /4 = 1.953 MHz gated PCLK
    (0x6B, 0x0A),  # DBLV: Bypass PLL (1x), internal regulator enabled
    (0x11, 0x01),  # CLKRC: Prescaler divide by 2
    (0x09, 0x00),  # COM2: 1x output drive capability (prevents wire ringing)
    (0x15, 0x22),  # COM10: Bit 5 (0x20) gates PCLK during HREF blanking + Bit 1 (0x02) active-HIGH VSYNC

    # QQVGA (160x120) downsampling & windowing
    (0x0C, 0x04),  # COM3: Enable DCW / scaling
    (0x3E, 0x1A),  # COM14: Manual scaling, PCLK divide by 4
    (0x70, 0x3A),  # SCALING_XSC
    (0x71, 0x35),  # SCALING_YSC
    (0x72, 0x22),  # SCALING_DCWCTR: Downsample by 4 (640x480 -> 160x120)
    (0x73, 0xF2),  # SCALING_PCLK_DIV: DSP divide by 4
    (0xA2, 0x02),  # SCALING_PCLK_DELAY
    (0x17, 0x16),  # HSTART
    (0x18, 0x04),  # HSTOP
    (0x32, 0xA4),  # HREF
    (0x19, 0x02),  # VSTART
    (0x1A, 0x7A),  # VSTOP
    (0x03, 0x0A),  # VREF

    # YUV-to-RGB565 Color Matrix
    (0x4F, 0xB3),  # MTX1
    (0x50, 0xB3),  # MTX2
    (0x51, 0x00),  # MTX3
    (0x52, 0x3D),  # MTX4
    (0x53, 0xA7),  # MTX5
    (0x54, 0xE4),  # MTX6
    (0x58, 0x9E),  # MTXS: Matrix sign & auto contrast

    # Gamma curve
    (0x7A, 0x20), (0x7B, 0x10), (0x7C, 0x1E), (0x7D, 0x35),
    (0x7E, 0x5A), (0x7F, 0x69), (0x80, 0x76), (0x81, 0x80),
    (0x82, 0x88), (0x83, 0x8F), (0x84, 0x96), (0x85, 0xA3),
    (0x86, 0xAF), (0x87, 0xC4), (0x88, 0xD7), (0x89, 0xE8),

    # AWB (Auto White Balance) Calibration Curves (prevents color oscillation)
    (0x43, 0x0A), (0x44, 0xF0), (0x45, 0x34), (0x46, 0x58),
    (0x47, 0x28), (0x48, 0x3A), (0x59, 0x88), (0x5A, 0x88),
    (0x5B, 0x44), (0x5C, 0x67), (0x5D, 0x49), (0x5E, 0x0E),
    (0x6C, 0x0A), (0x6D, 0x55), (0x6E, 0x11), (0x6F, 0x9F),
    (0x6A, 0x40),  # GGAIN
    (0x01, 0x40),  # BLUE gain initial
    (0x02, 0x60),  # RED gain initial

    # AGC / AEC & 60 Hz Indoor Lighting Banding Filter
    (0x13, 0xE0),  # COM8: Fast AGC/AEC enable
    (0x00, 0x00),  # GAIN
    (0x10, 0x00),  # AECH
    (0x0D, 0x40),  # COM4
    (0x14, 0x18),  # COM9: Max AGC gain 4x
    (0x24, 0x95),  # AEW
    (0x25, 0x33),  # AEB
    (0x26, 0xE3),  # VPT
    (0x3B, 0x0A),  # COM11: Enable 60 Hz auto banding filter
    (0xA5, 0x02),  # BD60MAX: 60 Hz banding step limit
    (0x13, 0xEF),  # COM8: Enable AGC, AWB, AEC, and Banding Filter
]



# ov7670_webserver.py - Append after OV7670 initialization (requires Pico W / Pico 2 W)

WIFI_SSID = "SK_WiFiGIGA8F32_2.4G"
WIFI_PASSWORD = input('PASSWORD for %s = ' % WIFI_SSID)

HTML_PAGE = """<!DOCTYPE html>
<html>
<head>
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Pico W OV7670 Capture</title>
  <style>
    body { font-family: sans-serif; background: #121212; color: #eee; text-align: center; margin: 2rem; }
    img { width: 320px; height: 240px; image-rendering: pixelated; border: 2px solid #444; background: #000; display: block; margin: 1rem auto; }
    button { font-size: 1rem; padding: 0.7rem 1.5rem; cursor: pointer; background: #0078d4; color: #fff; border: none; border-radius: 6px; }
    button:disabled { background: #555; cursor: wait; }
    #status { color: #aaa; font-size: 0.9rem; margin-top: 0.5rem; }
  </style>
</head>
<body>
  <h2>OV7670 QQVGA (160x120)</h2>
  <img id="preview" src="/capture.bmp" alt="OV7670 Frame" onload="done('Frame updated')" onerror="done('Capture failed')">
  <button id="btn" onclick="capture()">Capture Image</button>
  <div id="status">Loading initial frame...</div>
  <script>
    function capture() {
      const btn = document.getElementById('btn');
      btn.disabled = true;
      document.getElementById('status').textContent = 'Capturing...';
      document.getElementById('preview').src = '/capture.bmp?t=' + Date.now();
    }
    function done(msg) {
      document.getElementById('btn').disabled = false;
      document.getElementById('status').textContent = msg;
    }
  </script>
</body>
</html>
"""


def make_rgb565_bmp_header(width, height):
    image_size = width * height * 2
    file_header = struct.pack("<2sIHHI", b"BM", 66 + image_size, 0, 0, 66)
    dib_header = struct.pack(
        "<IiiHHIIiiII",
        40, width, -height, 1, 16, 3, image_size, 2835, 2835, 0, 0
    )
    bitfields = struct.pack("<III", 0xF800, 0x07E0, 0x001F)
    return file_header + dib_header + bitfields


@micropython.viper
def swap_rgb565_endian(buf: ptr8, length: int):
    i: int = 0
    while i < length:
        msb: int = buf[i]
        buf[i] = buf[i + 1]
        buf[i + 1] = msb
        i += 2


def connect_wifi(ssid, password):
    wlan = network.WLAN(network.STA_IF)
    wlan.active(True)
    wlan.connect(ssid, password)
    while not wlan.isconnected():
        time.sleep_ms(250)
    ip = wlan.ifconfig()[0]
    print(f"Web server ready at: http://{ip}/")
    return ip


def start_web_server(cam, width=160, height=120):
    bmp_header = make_rgb565_bmp_header(width, height)
    total_len = len(bmp_header) + (width * height * 2)

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("0.0.0.0", 80))
    srv.listen(2)

    while True:
        conn = None
        try:
            conn, _ = srv.accept()
            req = conn.recv(512).decode("utf-8", "ignore")
            first_line = req.split("\r\n", 1)[0]

            if "GET /capture.bmp" in first_line:
                frame = cam.capture_rgb565(width, height)
                swap_rgb565_endian(frame, len(frame))

                conn.sendall(
                    f"HTTP/1.1 200 OK\r\n"
                    f"Content-Type: image/bmp\r\n"
                    f"Content-Length: {total_len}\r\n"
                    f"Cache-Control: no-store\r\n"
                    f"Connection: close\r\n\r\n".encode()
                )
                conn.sendall(bmp_header)
                conn.sendall(frame)
                del frame
                gc.collect()
            elif "GET /favicon.ico" in first_line:
                conn.sendall(b"HTTP/1.1 404 Not Found\r\nConnection: close\r\n\r\n")
            else:
                body = HTML_PAGE.encode()
                conn.sendall(
                    f"HTTP/1.1 200 OK\r\n"
                    f"Content-Type: text/html; charset=utf-8\r\n"
                    f"Content-Length: {len(body)}\r\n"
                    f"Connection: close\r\n\r\n".encode()
                )
                conn.sendall(body)
        except Exception as e:
            print("Server error:", e)
        finally:
            if conn:
                conn.close()


def main():
    cam = OmniVisionPIO(sccb_addr=0x21)
    cam.hw_reset()

    pid = cam.read_reg(0x0A)
    ver = cam.read_reg(0x0B)
    chip_id = (pid << 8) | ver
    print(f"OV7670 Chip ID: 0x{chip_id:04X}")
    if chip_id != 0x7673:
        raise RuntimeError(
            f"SCCB communication failed (got 0x{chip_id:04X}, expected 0x7673). "
            "Check GP11 (XCLK), GP12 (SIOD), GP13 (SIOC), GP14 (RESET), PWDN->GND, and 4.7k pull-ups."
        )

    cam.write_table(OV7670_QQVGA_RGB565)
    time.sleep_ms(200)

    # Flush 2 warm-up frames so AEC/AGC/AWB stabilizes
    for _ in range(2):
        _ = cam.capture_rgb565(160, 120)
    gc.collect()

    connect_wifi(WIFI_SSID, WIFI_PASSWORD)
    start_web_server(cam, width=160, height=120)


if __name__ == "__main__":
    main()

