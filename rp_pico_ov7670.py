#
# TITLE: RP-pico WH + OV7670
# AUTHOR: Hyunseung Yoo
# PURPOSE:
# REVISION:
# REFERENCE: Google Gemini 4 hydrogen (high)
#

import gc
import time
import rp2
import machine

# STEP 1: garbage collection
gc.collect()

# STEP 2: QQVGA 160 x 120, RGB565 2 bytes/pixel
WIDTH, HEIGHT = 160, 120
BUF_SIZE = WIDTH * HEIGHT * 2		# 38,400 bytes
frame_buf = bytearray(BUF_SIZE)

# STEP 3: SPI
OV7670_ADDR = 0x21

# STEP 4: core register table for QQVGA(160x120) RGB565 output
QQVGA_RGB565_REGS = []
QQVGA_RGB565_REGS.append( (0x12, 0x80) )		# COM7: soft reset
QQVGA_RGB565_REGS.append( (0x12, 0x04) )		# COM7: RGB output mode
QQVGA_RGB565_REGS.append( (0x40, 0xD0) )		# COM15: RGB565 fortmat & output range (0x00~0xFF)
QQVGA_RGB565_REGS.append( (0x11, 0x01) )		# CLKRC: internal clock
QQVGA_RGB565_REGS.append( (0x0C, 0x04) )		# COM3: DCW(downsampling) scaling activation
QQVGA_RGB565_REGS.append( (0x3E, 0x1A) )		# COM14: passive scaling & PCLK (/4)
QQVGA_RGB565_REGS.append( (0x70, 0x3A) )		# SCALING_XSC: horizontal scaling coefficient
QQVGA_RGB565_REGS.append( (0x71, 0x35) )		# SCALING_YSC: vertical scaling coefficient
QQVGA_RGB565_REGS.append( (0x72, 0x22) )		# SCALING_DCWCTR: hori/vert/ 1/4 downsampling (640x480 -> 160x120)
QQVGA_RGB565_REGS.append( (0x73, 0xF2) )		# SCALING_PCLK_DIV: DSP scaling clock 4
QQVGA_RGB565_REGS.append( (0xA2, 0x02) )		# SCALING_PCLK_DELAY: pixel clock delay
QQVGA_RGB565_REGS.append( (0x15, 0x00) )		# COM10: default polarity (VSYNC/HREF/PCLK)
QQVGA_RGB565_REGS.append( (0x4F, 0x80) )		# default clock matrix
QQVGA_RGB565_REGS.append( (0x50, 0x80) )		# default clock matrix
QQVGA_RGB565_REGS.append( (0x51, 0x00) )		# default clock matrix
QQVGA_RGB565_REGS.append( (0x52, 0x22) )		# default clock matrix
QQVGA_RGB565_REGS.append( (0x53, 0x5E) )		# default clock matrix
QQVGA_RGB565_REGS.append( (0x54, 0x80) )		# default clock matrix
QQVGA_RGB565_REGS.append( (0x58, 0x9E) )		# default clock matrix

# STEP 5: PIO assemly, VSYNC/HREF sync -> capture 8bits(GP9~7) after each PCLK rising edge
@rp2.asm_pio(
    in_shiftdir=rp2.PIO.SHIFT_RIGHT, 	# little endian memory byte sequence conservation
    autopush=True,						# 32bits(4 bytes) accumulation -> automatic RX FIFO transfer
    push_thresh=32
)

#
def ov7670_capture():
    wrap_target()
    wait(1, gpio, 11)			# VSYNC high
    wait(0, gpio, 11)			# VSYNC low -> new frame
    
    label('capture_loop')
    wait(1, gpio, 12)			# HREF high
    wait(1, gpio, 13)			# PLCK rising edge
    in_(pins, 8)				# GP0~GP7 piin state 8bits reading
    wait(0, gpio, 13)			# PCLK falling edge
    wrap()

#
def init_camera():
    # XCLK master clock output (GP10, 12.5MHz, duty ratio 50%)
    xclk = machine.PWM( machine.Pin(10), freq=12_500_000, duty_u16=32768)
    time.sleep_ms(50)		# PLL stabilization
    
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
        in_base=machine.Pin(0)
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
# MAIN
#

xclk, i2c = init_camera()
sm, dma = setup_pio_and_dma()
print(sm)
print(dma)


print('camera initialization completed. frame capture start...')
capture_frame(sm, dma, frame_buf)
print('capture completed! first 4pixel(8bytes) data: %s' % list(frame_buf[:8]))
