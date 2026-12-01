#
# TITLE: RP-pico WH web server + OV7670
# AUTHOR: Hyunseung Yoo
# PURPOSE:
# REVISION:
# REFERENCE: Google Gemini 4 hydrogen (high)
#

import gc
import time
import struct
import network
import asyncio
import rp2
import machine


# STEP 0: USER INPUT for network
WIFI_SSID = input('YOUR_WIFI_SSID:')
WIFI_PASSWORD = input('YOUR_WIFI_PASSWORD:')


# STEP 1: garbage collection
gc.collect()


# STEP 2: QQVGA 160 x 120, RGB565 2 bytes/pixel
WIDTH, HEIGHT = 160, 120
BUF_SIZE = WIDTH * HEIGHT * 2			# 38,400 bytes
frame_buf = bytearray(BUF_SIZE)			# SRAM
frame_view = memoryview(frame_buf)


# STEP 3: SPI
OV7670_ADDR = 0x21

# --- Pin Configuration (Standard 18-Pin OV7670) ---
PIN_D0 = 0       # D0..D7 must be consecutive: GP0..GP7
PIN_SDA = 8      # SIOD (Requires external 4.7k pull-up to 3.3V)
PIN_SCL = 9      # SIOC (Requires external 4.7k pull-up to 3.3V)
PIN_XCLK = 10    # Master clock output from Pico to OV7670
PIN_VSYNC = 11   # Frame sync
PIN_HREF = 12    # Line valid
PIN_PCLK = 13    # Pixel clock


# STEP 4: core register table for QQVGA(160x120) RGB565 output
QQVGA_RGB565_REGS = []
QQVGA_RGB565_REGS.append( (0x12, 0x80) )		# COM7: soft reset
QQVGA_RGB565_REGS.append( (0x12, 0x04) )		# COM7: RGB mode (0x04) + Color Bar test pattern (0x02)
QQVGA_RGB565_REGS.append( (0x40, 0xD0) )		# COM15: RGB565 full output range (0x00..0xFF)
QQVGA_RGB565_REGS.append( (0x11, 0x03) )		# CLKRC: Divide internal clock by 4 (slows PCLK for clean probing)
QQVGA_RGB565_REGS.append( (0x0C, 0x04) )		# COM3: DCW(downsampling) scaling activation
QQVGA_RGB565_REGS.append( (0x3E, 0x1A) )		# COM14: Manual scaling + PCLK divide
QQVGA_RGB565_REGS.append( (0x70, 0x3A) )		# SCALING_XSC: horizontal scaling coefficient
QQVGA_RGB565_REGS.append( (0x71, 0x35) )		# SCALING_YSC: vertical scaling coefficient
QQVGA_RGB565_REGS.append( (0x72, 0x22) )		# SCALING_DCWCTR: Downsample to VGA (640x480) -> QQVGA (160x120)
QQVGA_RGB565_REGS.append( (0x73, 0xF2) )		# SCALING_PCLK_DIV: DSP clock divide
QQVGA_RGB565_REGS.append( (0xA2, 0x02) )		# SCALING_PCLK_DELAY: pixel clock delay
QQVGA_RGB565_REGS.append( (0x15, 0x00) )		# COM10: default polarity (VSYNC/HREF/PCLK)
QQVGA_RGB565_REGS.append( (0x4F, 0x80) )		# default clock matrix
QQVGA_RGB565_REGS.append( (0x50, 0x80) )		# default clock matrix
QQVGA_RGB565_REGS.append( (0x51, 0x00) )		# default clock matrix
QQVGA_RGB565_REGS.append( (0x52, 0x22) )		# default clock matrix
QQVGA_RGB565_REGS.append( (0x53, 0x5E) )		# default clock matrix
QQVGA_RGB565_REGS.append( (0x54, 0x80) )		# default clock matrix
QQVGA_RGB565_REGS.append( (0x58, 0x9E) )		# default clock matrix


# STEP 5: 16-bit RGB565 BMP
def build_bmp_header(width, height):
    pixel_bytes = width * height * 2
    header_size = 14 + 40 + 12		# 66 bytes total
    file_size = header_size + pixel_bytes

    # 14-byte BITMAPFILEHEADER
    file_header = struct.pack("<2sIHHI", b"BM", file_size, 0, 0, header_size)

    # 40-byte BITMAPINFOHEADER (negative height = top-down scanlines)
    info_header = struct.pack(
        "<IiiHHIIiiII",
        40,           # biSize
        width,        # biWidth (160)
        -height,      # biHeight (-120)
        1,            # biPlanes
        16,           # biBitCount (16-bit RGB565)
        3,            # biCompression (BI_BITFIELDS)
        pixel_bytes,  # biSizeImage
        2835,         # biXPelsPerMeter
        2835,         # biYPelsPerMeter
        0,            # biClrUsed
        0             # biClrImportant
    )

    # 12-byte RGB565 channel bit masks
    color_masks = struct.pack("<III", 0xF800, 0x07E0, 0x001F)
    return file_header + info_header + color_masks

BMP_HEADER = build_bmp_header(WIDTH, HEIGHT)


# STEP 5: PIO assemly, VSYNC/HREF sync -> capture 8bits(GP9~7) after each PCLK rising edge
@rp2.asm_pio(
    in_shiftdir=rp2.PIO.SHIFT_RIGHT, 	# Pack first byte into LSB (little-endian)
    autopush=True,						# Push to RX FIFO every 32 bits (4 bytes)
    push_thresh=32
)

#
def ov7670_capture():
    # 1. Wait for a fresh frame boundary (VSYNC High -> Low)
    wait(1, gpio, 11)			# VSYNC high
    wait(0, gpio, 11)			# VSYNC low -> new frame
    
    # 2. Sample bytes on PCLK rising edges while HREF is High
    label('capture_loop')
    wrap_target()				# must be here to avoid 
    wait(1, gpio, 12)			# Block until HREF goes High (active row)
    wait(1, gpio, 13)			# Wait for PCLK rising edge (data valid window)
    in_(pins, 8)				# Read D0..D7 simultaneously in 1 clock cycle (8 ns)
    wait(0, gpio, 13)			# Wait for PCLK falling edge before next sample
    wrap()

#
def init_camera():
    # XCLK master clock output (GP10, 12.5MHz, duty ratio 50%)
    xclk = machine.PWM( machine.Pin(10), freq=12_500_000, duty_u16=32768)
    time.sleep_ms(20)		# PLL stabilization
    
    # I2C(SCCB) initialization (GP8=SDA, GP9=SCL)
    i2c = machine.I2C(0, sda=machine.Pin(8), scl=machine.Pin(9), freq=100_000)
    devices = i2c.scan()
    if OV7670_ADDR not in devices:
        raise RuntimeError('OV7670 not found. searched I2C addr. %s' % devices)
    
    # register sequential writing
    for reg, val in QQVGA_RGB565_REGS:
        i2c.writeto(OV7670_ADDR, bytes([reg, val]))
        if reg == 0x12 and val == 0x80:
            time.sleep_ms(20)
            
    return xclk, i2c

#
def setup_pio_and_dma():
    # data pin (GP0~GP7) & sync pin (GP11~GP13) input setting
    for pin_num in list(range(8)) + [11, 12, 13]:
        machine.Pin(pin_num, machine.Pin.IN)
        
    # PIO0 state machine 0 initialization (max speed 125MHz operation to catch PCLK edge)
    sm = rp2.StateMachine(
        0,
        ov7670_capture,
        freq=125_000_000,
        in_base=machine.Pin(0)			# starting from GP0
    )
    dma = rp2.DMA()
    
    #
    return sm, dma

#
def capture_frame(sm, dma, target_buf):
    #
    sm.active(0)
    sm.restart()
    
    # PIO RX FIFO
    while sm.rx_fifo():
        sm.get()
        
    # DMA setup: size=2 (32bits word unit), target_sel=4 (DREQ_PIO0_RX0)
    ctrl = dma.pack_ctrl(
        size=2,
        inc_read=False,
        inc_write=True,
        treq_sel=4
    )
    
    dma.config(
        read=sm,
        write=target_buf,
        count=len(target_buf) // 4,		# 32bits word number (38,400 / 4 = 9,600)
        ctrl=ctrl,
        trigger=True
    )
    
    sm.active(1)			# PIO capture start
    while dma.active():		# 1 frame (38,400 byte) transfer complete
        pass

    sm.active(0)
    
#
def capture_frame_to_sram(sm, dma):
    #
    sm.active(0)
    sm.restart()
    
    # PIO RX FIFO
    while sm.rx_fifo():
        sm.get()
        
    # size=1 -> 16-bit half-word transfer; treq_sel=4 -> DREQ_PIO0_RX0
    ctrl = dma.pack_ctrl(
        size=1,
        inc_read=False,
        inc_write=True,
        treq_sel=4
    )
    
    dma.config(
        read=sm,
        write=frame_buf,
        count=BUF_SIZE // 2,		# 19,200 16-bit pixels
        ctrl=ctrl,
        trigger=True
    )
    
    sm.active(1)			# PIO capture start
    while dma.active():		# 1 frame (38,400 byte) transfer complete
        pass

    sm.active(0)
    
#
def connect_wifi():
    wlan = network.WLAN(network.STA_IF)
    wlan.active(True)
    # Disable Wi-Fi power-save mode to cut HTTP latency from ~200 ms to ~20 ms
    wlan.config(pm=0xA11140)
    wlan.connect(WIFI_SSID, WIFI_PASSWORD)

    while not wlan.isconnected():
        time.sleep_ms(250)

    ip = wlan.ifconfig()[0]
    print(f"Connected! Open http://{ip}/ in your browser")
    return wlan

#
HTML_PAGE = b"""<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
  <title>Pico W OV7670 QQVGA Viewer</title>
  <style>
    body { font-family: sans-serif; background: #111; color: #eee; text-align: center; margin-top: 30px; }
    img { width: 480px; height: 360px; image-rendering: pixelated; border: 2px solid #444; background: #000; }
    button { margin-top: 12px; padding: 8px 16px; font-size: 14px; cursor: pointer; }
  </style>
</head>
<body>
  <h2>OV7670 QQVGA (160&times;120) SRAM Stream</h2>
  <img id="cam" src="/frame.bmp" alt="OV7670 Frame"><br>
  <button id="toggle">Pause Stream</button>
  <p id="fps">FPS: --</p>
  <script>
    const img = document.getElementById('cam');
    const fpsEl = document.getElementById('fps');
    const btn = document.getElementById('toggle');
    let running = true;
    let lastTime = performance.now();

    function nextFrame() {
      if (!running) return;
      img.src = '/frame.bmp?t=' + Date.now();
    }

    img.onload = () => {
      const now = performance.now();
      const fps = 1000 / Math.max(now - lastTime, 1);
      lastTime = now;
      fpsEl.textContent = 'FPS: ' + fps.toFixed(1);
      nextFrame();
    };

    img.onerror = () => setTimeout(nextFrame, 300);

    btn.onclick = () => {
      running = !running;
      btn.textContent = running ? 'Pause Stream' : 'Resume Stream';
      if (running) nextFrame();
    };
  </script>
</body>
</html>
"""

capture_lock = asyncio.Lock()

#
async def handle_client(reader, writer, sm, dma):
    try:
        request_line = await reader.readline()
        if not request_line:
            return

        # Drain remaining HTTP request headers
        while True:
            line = await reader.readline()
            if not line or line == b"\r\n":
                break

        path = request_line.split(b" ")[1] if len(request_line.split(b" ")) > 1 else b"/"

        if path.startswith(b"/frame.bmp"):
            async with capture_lock:
                capture_frame_to_sram(sm, dma)
                writer.write(
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: image/bmp\r\n"
                    b"Content-Length: 38466\r\n"
                    b"Cache-Control: no-store\r\n"
                    b"Connection: close\r\n\r\n"
                )
                writer.write(BMP_HEADER)
                writer.write(frame_view)  # Zero-copy slice directly from SRAM
                await writer.drain()
        else:
            writer.write(
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: text/html; charset=utf-8\r\n"
                b"Content-Length: " + str(len(HTML_PAGE)).encode() + b"\r\n"
                b"Connection: close\r\n\r\n"
            )
            writer.write(HTML_PAGE)
            await writer.drain()
    except OSError:
        pass
    finally:
        writer.close()
        await writer.wait_closed()

#
# MAIN 1
#

async def main():
    #
    xclk, i2c = init_camera()
    sm, dma = setup_pio_and_dma()
    
    #
    connect_wifi()
    server = await asyncio.start_server(
        lambda r, w: handle_client(r, w, sm, dma),
        "0.0.0.0",
        80
    )
    
    # Keep the asyncio event loop running indefinitely
    try:
        while True:
            await asyncio.sleep(3600)
    finally:
        server.close()
        await server.wait_closed()


asyncio.run(main())


#
# MAIN 2
#

if False:
    xclk, i2c = init_camera()
    sm, dma = setup_pio_and_dma()
    print(sm)
    print(dma)

    print('camera initialization completed. frame capture start...')
    capture_frame(sm, dma, frame_buf)
    print('capture completed! first 4pixel(8bytes) data: %s' % list(frame_buf[:8]))

    wlan = connect_wifi()



