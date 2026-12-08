#
# TITLE: RP-pico WH web server + OV7670
# AUTHOR: Hyunseung Yoo
# PURPOSE:
# REVISION:
# REFERENCE: Google Gemini 4 hydrogen (high)
#


import errno
import gc
import network
import rp2
import socket
import struct
import time
from machine import Pin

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
        for sm_id in range(4):
            rp2.StateMachine(sm_id).active(0)
        rp2.PIO(0).remove_program()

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

    def capture_rgb565(self, width, height, buf=None, timeout_ms=1500):
        """Captures an exact (width * height * 2) byte RGB565 frame using hardware DMA."""
        total_words = (width * height * 2) // 4
        if buf is None:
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


# Verified OV7670 QQVGA (160x120) RGB565 Register Set
BASE_MTX = (0xB3, 0xB3, 0x00, 0x3D, 0xA7, 0xE4)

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
    (0x15, 0x22),  # COM10: Gate PCLK during HREF blanking (0x20) + active-HIGH VSYNC (0x02)

    # QQVGA (160x120) downsampling & windowing
    (0x0C, 0x04),  # COM3: Enable DCW / scaling
    (0x3E, 0x1A),  # COM14: Manual scaling, PCLK divide by 4
    (0x70, 0x3A),  # SCALING_XSC
    (0x71, 0x35),  # SCALING_YSC (bit 7 = 0: normal sensor output)
    (0x72, 0x22),  # SCALING_DCWCTR: Downsample by 4 (640x480 -> 160x120)
    (0x73, 0xF2),  # SCALING_PCLK_DIV: DSP divide by 4
    (0xA2, 0x02),  # SCALING_PCLK_DELAY
    (0x17, 0x16),  # HSTART
    (0x18, 0x04),  # HSTOP
    (0x32, 0xA4),  # HREF
    (0x19, 0x02),  # VSTART
    (0x1A, 0x7A),  # VSTOP
    (0x03, 0x0A),  # VREF

    # YUV-to-RGB565 Color Matrix (100% saturation baseline)
    (0x4F, 0xB3), (0x50, 0xB3), (0x51, 0x00),
    (0x52, 0x3D), (0x53, 0xA7), (0x54, 0xE4),
    (0x58, 0x9E),

    # Gamma curve
    (0x7A, 0x20), (0x7B, 0x10), (0x7C, 0x1E), (0x7D, 0x35),
    (0x7E, 0x5A), (0x7F, 0x69), (0x80, 0x76), (0x81, 0x80),
    (0x82, 0x88), (0x83, 0x8F), (0x84, 0x96), (0x85, 0xA3),
    (0x86, 0xAF), (0x87, 0xC4), (0x88, 0xD7), (0x89, 0xE8),

    # AWB (Auto White Balance) Calibration Curves
    (0x43, 0x0A), (0x44, 0xF0), (0x45, 0x34), (0x46, 0x58),
    (0x47, 0x28), (0x48, 0x3A), (0x59, 0x88), (0x5A, 0x88),
    (0x5B, 0x44), (0x5C, 0x67), (0x5D, 0x49), (0x5E, 0x0E),
    (0x6C, 0x0A), (0x6D, 0x55), (0x6E, 0x11), (0x6F, 0x9F),
    (0x6A, 0x40), (0x01, 0x40), (0x02, 0x60),

    # AGC / AEC & 60 Hz Indoor Lighting Banding Filter
    (0x13, 0xE0), (0x00, 0x00), (0x10, 0x00), (0x0D, 0x40),
    (0x14, 0x18), (0x24, 0x95), (0x25, 0x33), (0x26, 0xE3),
    (0x3B, 0x0A), (0xA5, 0x02),
    (0x13, 0xEF),  # COM8: Enable AGC (0x04), AWB (0x02), AEC (0x01), Banding (0x08)
    (0x55, 0x00),  # BRIGHT: 0
    (0x56, 0x40),  # CONTRAS: 64 (1.0x)
    (0x3F, 0x00),  # EDGE: 0 (sharpness off)
    (0x1E, 0x00),  # MVFP: Normal orientation
]


WIFI_SSID = "SK_WiFiGIGA8F32_2.4G"
WIFI_PASSWORD = input("PASSWORD for %s = " % WIFI_SSID)

HTML_PAGE = """<!DOCTYPE html>
<html>
<head>
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Pico W OV7670 Studio</title>
  <style>
    body { font-family: sans-serif; background: #121212; color: #eee; text-align: center; margin: 1.2rem; }
    img { width: 320px; height: 240px; image-rendering: pixelated; border: 2px solid #444; background: #000; display: block; margin: 0.8rem auto; }
    .btn-row { display: flex; justify-content: center; gap: 0.6rem; margin-bottom: 0.9rem; flex-wrap: wrap; }
    button { font-size: 0.9rem; padding: 0.55rem 1.1rem; cursor: pointer; background: #0078d4; color: #fff; border: none; border-radius: 6px; }
    button:disabled { background: #444; color: #888; cursor: not-allowed; }
    button.live { background: #107c10; }
    button.live.active { background: #d83b01; }
    button.secondary { background: #333; }
    .panel { max-width: 360px; margin: 0 auto; background: #1e1e1e; padding: 0.9rem 1rem; border-radius: 8px; border: 1px solid #333; text-align: left; }
    .sec { font-size: 0.75rem; text-transform: uppercase; letter-spacing: 0.06em; color: #888; margin: 0.8rem 0 0.45rem; border-top: 1px solid #2c2c2c; padding-top: 0.6rem; }
    .sec:first-child { border-top: none; margin-top: 0; padding-top: 0; }
    .ctrl { margin-bottom: 0.7rem; }
    .ctrl-hdr { display: flex; justify-content: space-between; font-size: 0.86rem; margin-bottom: 0.25rem; }
    input[type=range] { width: 100%; accent-color: #0078d4; cursor: pointer; margin: 0; }
    .grid2 { display: grid; grid-template-columns: 1fr 1fr; gap: 0.5rem; margin-bottom: 0.6rem; }
    select { width: 100%; background: #2a2a2a; color: #eee; border: 1px solid #444; border-radius: 5px; padding: 0.4rem; font-size: 0.85rem; }
    .chk-row { display: flex; justify-content: space-between; font-size: 0.85rem; margin-top: 0.4rem; }
    #status { color: #aaa; font-size: 0.85rem; margin-top: 0.6rem; }
  </style>
</head>
<body>
  <h3 style="margin:0.2rem 0">OV7670 QQVGA (160x120)</h3>
  <img id="preview" src="/capture.bmp" alt="OV7670" onload="onLoad()" onerror="onErr()">

  <div class="btn-row">
    <button id="capBtn" onclick="captureOnce()">Capture Image</button>
    <button id="streamBtn" class="live" onclick="toggleStream()">Start Live Stream</button>
  </div>

  <div class="panel">
    <div class="sec">Exposure &amp; Gain</div>
    <div class="ctrl">
      <div class="ctrl-hdr">
        <label><input type="checkbox" id="aecChk" checked onchange="setAec(this.checked)"> Auto Exposure</label>
        <span id="expVal">Auto</span>
      </div>
      <input type="range" id="expSl" min="1" max="510" value="250" oninput="setExp(this.value)">
    </div>
    <div class="ctrl">
      <div class="ctrl-hdr">
        <label><input type="checkbox" id="agcChk" checked onchange="setAgc(this.checked)"> Auto Gain</label>
        <span id="gainVal">Auto</span>
      </div>
      <input type="range" id="gainSl" min="0" max="127" value="16" oninput="setGain(this.value)">
    </div>

    <div class="sec">Tone &amp; Sharpness</div>
    <div class="ctrl">
      <div class="ctrl-hdr"><span>Brightness</span><span id="briVal">0</span></div>
      <input type="range" id="briSl" min="-127" max="127" value="0" oninput="setRange('bri','briVal',this.value)">
    </div>
    <div class="ctrl">
      <div class="ctrl-hdr"><span>Contrast</span><span id="conVal">64</span></div>
      <input type="range" id="conSl" min="0" max="160" value="64" oninput="setRange('con','conVal',this.value)">
    </div>
    <div class="ctrl">
      <div class="ctrl-hdr"><span>Saturation</span><span id="satVal">100%</span></div>
      <input type="range" id="satSl" min="0" max="200" value="100" oninput="setRange('sat','satVal',this.value,'%')">
    </div>
    <div class="ctrl">
      <div class="ctrl-hdr"><span>Sharpness</span><span id="shpVal">0</span></div>
      <input type="range" id="shpSl" min="0" max="31" value="0" oninput="setRange('sharp','shpVal',this.value)">
    </div>

    <div class="sec">White Balance, Effects &amp; Optics</div>
    <div class="grid2">
      <div>
        <div style="font-size:0.78rem;color:#aaa;margin-bottom:0.2rem">White Balance</div>
        <select id="wbSel" onchange="sendCtrl('/ctrl?wb='+this.value)">
          <option value="auto" selected>Auto (AWB)</option>
          <option value="daylight">Daylight</option>
          <option value="cloudy">Cloudy</option>
          <option value="indoor">Indoor (Warm)</option>
          <option value="fluorescent">Fluorescent</option>
        </select>
      </div>
      <div>
        <div style="font-size:0.78rem;color:#aaa;margin-bottom:0.2rem">Color Effect</div>
        <select id="fxSel" onchange="sendCtrl('/ctrl?fx='+this.value)">
          <option value="normal" selected>Normal</option>
          <option value="negative">Negative</option>
          <option value="bw">Black &amp; White</option>
          <option value="sepia">Sepia / Antique</option>
          <option value="bluish">Bluish</option>
        </select>
      </div>
    </div>

    <div class="chk-row">
      <label><input type="checkbox" id="hmChk" onchange="setFlip()"> Mirror</label>
      <label><input type="checkbox" id="vfChk" onchange="setFlip()"> V-Flip</label>
      <label><input type="checkbox" id="barChk" onchange="sendCtrl('/ctrl?bar='+(this.checked?1:0))"> Color Bars</label>
    </div>

    <div style="text-align:right;margin-top:0.8rem">
      <button class="secondary" style="padding:0.4rem 0.85rem;font-size:0.8rem" onclick="resetAll()">Reset All</button>
    </div>
  </div>

  <div id="status">Loading initial frame...</div>

  <script>
    let streaming = false, lastTs = 0, timer = null, pending = null;
    const $ = id => document.getElementById(id);

    function reqFrame() { $('preview').src = '/capture.bmp?t=' + Date.now(); }

    function captureOnce() {
      if (streaming) return;
      $('capBtn').disabled = true;
      $('status').textContent = 'Capturing...';
      reqFrame();
    }

    function toggleStream() {
      streaming = !streaming;
      const sb = $('streamBtn'), cb = $('capBtn');
      if (streaming) {
        sb.textContent = 'Stop Live Stream';
        sb.classList.add('active');
        cb.disabled = true;
        lastTs = performance.now();
        $('status').textContent = 'Starting stream...';
        reqFrame();
      } else {
        sb.textContent = 'Start Live Stream';
        sb.classList.remove('active');
        cb.disabled = false;
        $('status').textContent = 'Stream stopped';
      }
    }

    function onLoad() {
      if (streaming) {
        const now = performance.now();
        const fps = (1000 / Math.max(1, now - lastTs)).toFixed(1);
        lastTs = now;
        $('status').textContent = 'Live: ' + fps + ' FPS';
        setTimeout(reqFrame, 40);
      } else {
        $('capBtn').disabled = false;
        $('status').textContent = 'Frame updated';
      }
    }

    function onErr() {
      if (streaming) { setTimeout(reqFrame, 250); }
      else { $('capBtn').disabled = false; $('status').textContent = 'Capture failed'; }
    }

    function sendCtrl(url) {
      pending = url;
      if (timer) return;
      timer = setTimeout(() => {
        const u = pending; pending = null; timer = null;
        fetch(u).then(() => { if (!streaming) captureOnce(); }).catch(() => {});
      }, 120);
    }

    function setAec(auto) {
      $('expVal').textContent = auto ? 'Auto' : $('expSl').value;
      sendCtrl(auto ? '/ctrl?aec=1' : '/ctrl?aec=0&exp=' + $('expSl').value);
    }
    function setExp(v) {
      $('aecChk').checked = false;
      $('expVal').textContent = v;
      sendCtrl('/ctrl?aec=0&exp=' + v);
    }
    function setAgc(auto) {
      $('gainVal').textContent = auto ? 'Auto' : $('gainSl').value;
      sendCtrl(auto ? '/ctrl?agc=1' : '/ctrl?agc=0&gain=' + $('gainSl').value);
    }
    function setGain(v) {
      $('agcChk').checked = false;
      $('gainVal').textContent = v;
      sendCtrl('/ctrl?agc=0&gain=' + v);
    }
    function setRange(param, lbl, v, suffix='') {
      $(lbl).textContent = v + suffix;
      sendCtrl('/ctrl?' + param + '=' + v);
    }
    function setFlip() {
      sendCtrl('/ctrl?hm=' + ($('hmChk').checked ? 1 : 0) + '&vf=' + ($('vfChk').checked ? 1 : 0));
    }
    function resetAll() {
      $('aecChk').checked = true; $('expSl').value = 250; $('expVal').textContent = 'Auto';
      $('agcChk').checked = true; $('gainSl').value = 16; $('gainVal').textContent = 'Auto';
      $('briSl').value = 0; $('briVal').textContent = '0';
      $('conSl').value = 64; $('conVal').textContent = '64';
      $('satSl').value = 100; $('satVal').textContent = '100%';
      $('shpSl').value = 0; $('shpVal').textContent = '0';
      $('wbSel').value = 'auto'; $('fxSel').value = 'normal';
      $('hmChk').checked = false; $('vfChk').checked = false; $('barChk').checked = false;
      sendCtrl('/ctrl?reset=1');
    }
  </script>
</body>
</html>
"""


class OV7670Controls:
    """Tracks COM8 and orientation state so individual ISP controls never overwrite each other."""
    WB_PRESETS = {
        "daylight": (0x58, 0x48),     # (BLUE 0x01, RED 0x02)
        "cloudy": (0x48, 0x58),
        "indoor": (0x74, 0x3C),
        "fluorescent": (0x62, 0x4E),
    }

    def __init__(self, cam):
        self.cam = cam
        self.com8 = 0xEF  # Bit 3: Banding, Bit 2: AGC, Bit 1: AWB, Bit 0: AEC
        self.hmirror = 0
        self.vflip = 0

    def apply(self, params):
        if params.get("reset") == "1":
            self.reset()
            return

        if "aec" in params:
            if params["aec"] == "1":
                self.com8 |= 0x01
                self.cam.write_reg(0x13, self.com8)
            else:
                self.com8 &= ~0x01
                self.cam.write_reg(0x13, self.com8)
                self._write_exp(int(params.get("exp", "250")))
        elif "exp" in params:
            self.com8 &= ~0x01
            self.cam.write_reg(0x13, self.com8)
            self._write_exp(int(params["exp"]))

        if "agc" in params:
            if params["agc"] == "1":
                self.com8 |= 0x04
                self.cam.write_reg(0x13, self.com8)
            else:
                self.com8 &= ~0x04
                self.cam.write_reg(0x13, self.com8)
                self._write_gain(int(params.get("gain", "16")))
        elif "gain" in params:
            self.com8 &= ~0x04
            self.cam.write_reg(0x13, self.com8)
            self._write_gain(int(params["gain"]))

        if "bri" in params:
            self._write_brightness(int(params["bri"]))

        if "con" in params:
            c = max(0, min(255, int(params["con"])))
            self.cam.write_reg(0x56, c)

        if "sat" in params:
            self._write_saturation(int(params["sat"]))

        if "sharp" in params:
            s = max(0, min(31, int(params["sharp"])))
            self.cam.write_reg(0x3F, s)

        if "wb" in params:
            self._write_wb(params["wb"])

        if "fx" in params:
            self._write_fx(params["fx"])

        if "hm" in params or "vf" in params:
            if "hm" in params:
                self.hmirror = 1 if params["hm"] == "1" else 0
            if "vf" in params:
                self.vflip = 1 if params["vf"] == "1" else 0
            mvfp = (0x20 if self.hmirror else 0x00) | (0x10 if self.vflip else 0x00)
            self.cam.write_reg(0x1E, mvfp)

        if "bar" in params:
            # SCALING_YSC (0x71): bit 7 enables OV7670 hardware 8-bar color test pattern
            self.cam.write_reg(0x71, 0xB5 if params["bar"] == "1" else 0x35)

    def _write_exp(self, val):
        val = max(1, min(510, val))
        self.cam.write_reg(0x07, (val >> 10) & 0x3F)  # AECHH: AEC[15:10]
        self.cam.write_reg(0x10, (val >> 2) & 0xFF)   # AECH:  AEC[9:2]
        self.cam.write_reg(0x04, val & 0x03)          # COM1:  AEC[1:0]

    def _write_gain(self, val):
        self.cam.write_reg(0x00, max(0, min(127, val)))

    def _write_brightness(self, bri):
        bri = max(-127, min(127, bri))
        # BRIGHT (0x55) uses sign-and-magnitude: bit 7 = 1 for negative
        reg_val = (0x80 | (-bri)) if bri < 0 else bri
        self.cam.write_reg(0x55, reg_val)

    def _write_saturation(self, pct):
        scale = max(0, min(200, pct)) / 100.0
        for idx, base in enumerate(BASE_MTX):
            self.cam.write_reg(0x4F + idx, min(255, int(base * scale + 0.5)))

    def _write_wb(self, mode):
        if mode == "auto":
            self.com8 |= 0x02
            self.cam.write_reg(0x13, self.com8)
        elif mode in self.WB_PRESETS:
            self.com8 &= ~0x02
            self.cam.write_reg(0x13, self.com8)
            blue_g, red_g = self.WB_PRESETS[mode]
            self.cam.write_reg(0x01, blue_g)
            self.cam.write_reg(0x02, red_g)

    def _write_fx(self, fx):
        if fx == "negative":
            self.cam.write_reg(0x3A, 0x24)  # TSLB bit 5: Negative image
        elif fx == "bw":
            self.cam.write_reg(0x3A, 0x14)  # TSLB bit 4: Fixed UV
            self.cam.write_reg(0x67, 0x80)  # MANU
            self.cam.write_reg(0x68, 0x80)  # MANV
        elif fx == "sepia":
            self.cam.write_reg(0x3A, 0x14)
            self.cam.write_reg(0x67, 0x40)
            self.cam.write_reg(0x68, 0xA0)
        elif fx == "bluish":
            self.cam.write_reg(0x3A, 0x14)
            self.cam.write_reg(0x67, 0xA0)
            self.cam.write_reg(0x68, 0x40)
        else:
            self.cam.write_reg(0x3A, 0x04)  # Normal RGB565 output
            self.cam.write_reg(0x67, 0x80)
            self.cam.write_reg(0x68, 0x80)

    def reset(self):
        self.com8 = 0xEF
        self.hmirror = 0
        self.vflip = 0
        self.cam.write_reg(0x13, 0xEF)
        self.cam.write_reg(0x55, 0x00)
        self.cam.write_reg(0x56, 0x40)
        self.cam.write_reg(0x3F, 0x00)
        self.cam.write_reg(0x1E, 0x00)
        self.cam.write_reg(0x71, 0x35)
        self._write_saturation(100)
        self._write_fx("normal")


def parse_query_params(first_line):
    parts = first_line.split(" ")
    if len(parts) < 2 or "?" not in parts[1]:
        return {}
    qs = parts[1].split("?", 1)[1]
    params = {}
    for pair in qs.split("&"):
        if "=" in pair:
            k, v = pair.split("=", 1)
            params[k] = v
    return params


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
    print(f"Web server ready at: http://{ip}/ (Free RAM: {gc.mem_free()} bytes)")
    return ip


def send_chunked(conn, data, chunk_size=1460):
    mv = memoryview(data)
    total = len(mv)
    offset = 0
    while offset < total:
        end = min(offset + chunk_size, total)
        try:
            sent = conn.send(mv[offset:end])
            if not sent:
                time.sleep_ms(5)
                continue
            offset += sent
            time.sleep_ms(3)
        except OSError as e:
            if e.args[0] in (errno.EAGAIN, errno.ENOMEM):
                time.sleep_ms(15)
            else:
                raise


def start_web_server(cam, ctrls, frame_buf, width=160, height=120):
    bmp_header = make_rgb565_bmp_header(width, height)
    total_len = len(bmp_header) + len(frame_buf)

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("0.0.0.0", 80))
    srv.listen(1)

    while True:
        conn = None
        try:
            conn, _ = srv.accept()
            conn.settimeout(5.0)
            req = conn.recv(512).decode("utf-8", "ignore")
            if not req:
                continue
            first_line = req.split("\r\n", 1)[0]

            if "GET /capture.bmp" in first_line:
                cam.capture_rgb565(width, height, buf=frame_buf)
                swap_rgb565_endian(frame_buf, len(frame_buf))

                hdr = (
                    f"HTTP/1.1 200 OK\r\n"
                    f"Content-Type: image/bmp\r\n"
                    f"Content-Length: {total_len}\r\n"
                    f"Cache-Control: no-store\r\n"
                    f"Connection: close\r\n\r\n".encode()
                )
                send_chunked(conn, hdr)
                send_chunked(conn, bmp_header)
                send_chunked(conn, frame_buf)

            elif "GET /ctrl" in first_line:
                ctrls.apply(parse_query_params(first_line))
                send_chunked(
                    conn,
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: text/plain\r\n"
                    b"Content-Length: 2\r\n"
                    b"Cache-Control: no-store\r\n"
                    b"Connection: close\r\n\r\nOK",
                )

            elif "GET /favicon.ico" in first_line:
                send_chunked(conn, b"HTTP/1.1 404 Not Found\r\nConnection: close\r\n\r\n")

            else:
                body = HTML_PAGE.encode()
                hdr = (
                    f"HTTP/1.1 200 OK\r\n"
                    f"Content-Type: text/html; charset=utf-8\r\n"
                    f"Content-Length: {len(body)}\r\n"
                    f"Connection: close\r\n\r\n".encode()
                )
                send_chunked(conn, hdr)
                send_chunked(conn, body)
        except Exception as e:
            print("Server error:", e)
        finally:
            if conn:
                conn.close()
            gc.collect()


def main():
    gc.collect()
    frame_buf = bytearray(160 * 120 * 2)  # Single pre-allocated 38.4 KB buffer

    cam = OmniVisionPIO(sccb_addr=0x21)
    cam.hw_reset()

    pid = cam.read_reg(0x0A)
    ver = cam.read_reg(0x0B)
    chip_id = (pid << 8) | ver
    print(f"OV7670 Chip ID: 0x{chip_id:04X}")
    if chip_id != 0x7673:
        raise RuntimeError(
            f"SCCB communication failed (got 0x{chip_id:04X}, expected 0x7673)."
        )

    cam.write_table(OV7670_QQVGA_RGB565)
    time.sleep_ms(200)

    ctrls = OV7670Controls(cam)

    for _ in range(2):
        cam.capture_rgb565(160, 120, buf=frame_buf)
    gc.collect()

    connect_wifi(WIFI_SSID, WIFI_PASSWORD)
    start_web_server(cam, ctrls, frame_buf, width=160, height=120)


if __name__ == "__main__":
    main()

