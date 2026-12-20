#
# TITLE: RP-PICO W + SSD1306 + Web-server
# AUTHOR: Hyunseung Yoo
# PURPOSE:
# REVISION:
# REFERENCE: Google Gemini 4 He (high)


import time
import network
import rp2
import socket
from machine import Pin, I2C
from ssd1306 import SSD1306_I2C

# USER input
wifi_ssid = 'blackgom2'			# name
wifi_pswd = '         '			#
wifi_timeout = 20				# sec
web_port = 80

# I2C0 > pin
I2C_ID = 0
I2C_SDA_PIN = 0			# GP0
I2C_SCL_PIN = 1			# GP1

# SSD1306 128x64
SSD1306_WIDTH = 128		#
SSD1306_HEIGHT = 64		#
SSD1306_ADDR = 0x3C		# I2C default address

# pump control signal
gp2 = Pin(2, Pin.OUT, value=0)		# GP2
gp3 = Pin(3, Pin.OUT, value=0)		# GP3

# RP-PICO W > on-board LED
led = Pin('LED', Pin.OUT)

# HTML template (without external library)
HTML_TEMPLATE = '''<!DOCTYPE teml>
<html lang="kr">
<head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>PUMP on/off control signal</title>
    <style>
        body {
            font-family: system-ui, -apple-system, sans-serif;
            background: #0f172a;
            color: #f1f5f9;
            margin: 0;
            padding: 24px;
            text-align: center;
        }
        h1 {
            font-size: 1.4rem;
            margin-bottm: 24px;
        }
        .wrap {
            display: flex;
            flex-wrap: wrap;
            justify-content: center;
            gap: 16px;
        }
        .card {
            background: #1e293b;
            border-radius: 12px;
            padding: 20px;
            width: 220px;
            box-shadow: 0 4px 12px rgba(0, 0, 0, 0,35);
        }
        h2 {
            margin: 0 0 8px;
            font-size: 1.15rem;
        }
        .led {
            width: 44px;
            height: 44px;
            border-radius: 50%;
            margin: 12px auto;
        }
        .led.on {
            background: #22c55e;
            border: 2px solid #86efac;
            box-shadow: 0 0 18px #22c55e;
        }
        .led.off {
            background: #334155;
            border: 2px solid #475569;
            box-shadow: inset 0 2px 6px rgba(0, 0, 0, 0.6);
        }
        .state {
            font-size: 0.95rem;
            margin: 8px 0 16px;
            color: #cbd5e1;
        }
        .btns {
            display: flex;
            gap: 8px;
            justify-content: center;
        }
        .btn {
            padding: 10px 16px;
            border-radius: 8px;
            text-decoration: none;
            color: #ffffff;
            font-weight: 600;
            font-szie: 0.9rem;
            opacity: 0.45;
            border: 2px solid transparent;
        }
        .btn.on {
            background: #16a34a;
        }
        .btn.off {
            background: #dc2626;
        }
        .btn.active {
            opacity: 1;
            border-color: #f8fafc;
        }
    </style>
</head>
<body>
    <h1> PUMP on/off control signal</h1>
    <div class="wrap">
        <div class="card">
            <h2>GPIO 2</h2>
            <div class="led __GP2_LED__"></div>
            <div class="state">Output: __GP2_TEXT__</div>
            <div class="btns">
                <a class="btn on __GP2_ON_ACT__" href="/gp2/on">1 (ON)</a>
                <a class="btn off __GP2_OFF_ACT__" href="/gp2/off">0 (OFF)</a>
            </div>
        </div>
        <div class="card">
            <h2>GPIO 3</h3>
            <div class="led __GP3_LED__"></div>
            <div class="state">Output: __GP3_TEXT__</div>
            <div class="btns">
                <a class="btn on __GP3_ON_ACT__" href="/gp3/on">1 (ON)</a>
                <a class="btn off __GP3_OFF_ACT__" href="/gp3/off">0 (OFF)</a>
            </div>
        </div>
    </div>
</body>
</html>
'''


# function > SSD1306
def init_oled():
    #
    i2c = I2C( I2C_ID, sda=Pin(I2C_SDA_PIN), scl=Pin(I2C_SCL_PIN), freq=400_000)
    #
    devices = i2c.scan()
    #
    print('I2C devices found:', [hex(addr) for addr in devices])
    #
    if not devices:
        raise RuntimeError('no I2C devices... check wiring (SDA/SCL/VCC/GND)')
    #
    addr = SSD1306_ADDR if SSD1306_ADDR in devices else devices[0]
    #
    if addr != SSD1306_ADDR:
        print(f'use address {hex(addr)} instead of default address {hex(SSD1306_ADDR)}')
    #
    return SSD1306_I2C(SSD1306_WIDTH, SSD1306_HEIGHT, i2c, addr=addr)

# function > ssd1306
def show_lines(oled, title, lines):
    #
    oled.fill(0)
    oled.text(title[:16], 0, 0)
    oled.hline(0, 11, SSD1306_WIDTH, 1)
    #
    y = 18
    for line in lines:
        if y > SSD1306_HEIGHT - 8:
            break
        oled.text(str(line)[:16], 0, y)
        y += 12
    #
    oled.show()
    
# function > on-board wifi
def get_rssi(wlan):
    try:
        return wlan.status('rssi')
    except Exception:
        return None

# function > on-board wifi
def show_status(oled, ip, gp2_val, gp3_val, rssi=None):
    #
    gp2_txt = 'ON' if gp2_val else 'OFF'
    gp3_txt = 'ON' if gp3_val else 'OFF'
    #
    lines = [
        ip,
        f'GP2:{gp2_txt} GP3:{gp3_txt}',
    ]
    #
    if rssi is not None:
        lines.append(f'RSSI: {rssi} dBm')
    else:
        lines.append(f'HTTP Port: {web_port}')
    #
    show_lines(oled, 'Pump Web Server', lines)

# function > on-board wifi
def connect_wifi(oled, ssid, pswd, timeout=20):
    # korean wifi
    rp2.country('KR')
    # wlan
    wlan = network.WLAN(network.STA_IF)
    wlan.active(True)
    #
    if wlan.isconnected():
        led.on()
        return wlan
    #
    print(f'connecting to Wi-Fi: {wifi_ssid}')
    wlan.connect(ssid, pswd)
    
    #
    for elapsed in range(timeout):
        #
        status = wlan.status()
        # status < 0  : error
        # status >= 3 : connection and IP allocation completed
        if status < 0 or status >= 3:
            break
        #
        led.toggle()
        #
        dots = '.' * ((elapsed % 3)+1)
        show_lines(oled, 'RP-PICO wifi',
                   [ f'Connecting{dots}',
                     f'Wait {elapsed+1}/{timeout}',
                     ssid[:16] ])
        #
        print(f'waiting for connection... ({elapsed+1}/{timeout})s, status={status}')
        time.sleep(1)
    #
    status = wlan.status()
    #
    if status != 3:
        #
        led_off()
        #
        error_map = { -1: 'connection fail',
                      -2: 'AP not found',
                      -3: 'wrong password' }
        #
        error_msg = error_map.get(status, 'timeout')
        raise RuntimeError(f'wifi connection failed (status={status}: {error_msg}')
    #
    led.on()
    #
    return wlan
    
# function > web server > html
def build_html(gp2_val, gp3_val):
    html = HTML_TEMPLATE
    #
    html = html.replace('__GP2_LED__', 'on' if gp2_val else 'off')
    html = html.replace('__GP2_TEXT__', '1 (ON)' if gp2_val else '0 (OFF)')
    html = html.replace('__GP2_ON_ACT__', 'active' if gp2_val else '')
    html = html.replace('__GP2_OFF_ACT__', '' if gp2_val else 'active')
    #
    html = html.replace('__GP3_LED__', 'on' if gp3_val else 'off')
    html = html.replace('__GP3_TEXT__', '1 (ON)' if gp3_val else '0 (OFF)')
    html = html.replace('__GP3_ON_ACT__', 'active' if gp3_val else '')
    html = html.replace('__GP3_OFF_ACT__', '' if gp3_val else 'active')
    #
    return html

# function > web server
def run_web_server(oled, wlan, ip):
    #
    addr = socket.getaddrinfo('0.0.0.0', web_port)[0][-1]
    #
    server = socket.socket()
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(addr)
    server.listen(4)
    server.settimeout(1.0)
    #
    print(f'web server running: http://{ip}/')
    show_status(oled, ip, gp2.value(), gp3.value(), get_rssi(wlan))
    #
    try:
        while True:
            # task 1
            try:
                conn, client_addr = server.accept()
            except OSError as e:
                # 110: ETIMEDOUT
                # 11:  EAGAIN
                if e.args and e.args[0] in (110, 11):
                    continue
                raise
            # task 2
            try:
                conn.settimeout(2.0)
                request = conn.recv(1024)
                if not request:
                    continue
                #
                raw_line = request.split(b'\r\n', 1)[0]
                parts = raw_line.split(b' ')
                path = parts[1].split(b'?', 1)[0] if len(parts) >= 2 else b'/'
                #
                if path == b'/favicon.ico':
                    conn.sendall(b'HTTP/1.1 204 No Content\r\nConnection: close\r\n\r\n')
                    continue
                #
                changed = False
                if path == b'/gp2/on':
                    gp2.value(1)
                    changed = True
                elif path == b'/gp2/off':
                    gp2.value(0)
                    changed = True
                elif path == b'/gp3/on':
                    gp3.value(1)
                    changed = True
                elif path == b'/gp3/off':
                    gp3.value(0)
                    changed = True
                #
                if changed:
                    print(f'[{client_addr[0]}] {path.decode()} -> GP2={gp2.value()}, GP3={gp3.value()}')
                    show_status(oled, ip, gp2.value(), gp3.value(), get_rssi(wlan))
                    # redirect
                    conn.sendall(
                        b'HTTP/1.1 303 see other\r\n'
                        b'location: /\r\n'
                        b'cache-control no-store\r\n'
                        b'connection: close\r\n\r\n'
                    )
                    continue
                #
                body = build_html(gp2.value(), gp3.value()).encode('utf-8')
                header = (
                    'HTTP/1.1 200 OK\r\n'
                    'Content-Type: text/html; charset=utf-8\r\n'
                    'Cache-Control: no-store\r\n'
                    f'Content-Length: {len(body)}\r\n'
                    'Connection: close\r\n\r\n'
                ).encode('utf-8')
                #
                conn.sendall(header)
                conn.sendall(body)
            #
            except OSError as e:
                print('client communication error:', e)
            #
            finally:
                conn.close()
    #
    except KeyboardInterrupt:
        print('web server closed.')
    #
    finally:
        server.close()
        gp2.value(0)
        gp3.value(0)
        
            
#==========
# main
def main():
    #
    ssd1306 = init_oled()
    #
    show_lines(ssd1306, 'RP-PICO wifi', ['Initializing...'])
    #
    try:
        #
        wlan = connect_wifi(ssd1306, wifi_ssid, wifi_pswd, timeout=wifi_timeout)
        ip, subnet, gateway, dns = wlan.ifconfig()
        #
        print('wifi connection completed')
        print(f'IP      : {ip}')
        print(f'Subnet  : {subnet}')
        print(f'Gateway : {gateway}')
        print(f'DNS     : {dns}')
        #
        run_web_server(ssd1306, wlan, ip)
    #
    except Exception as e:
        print('exception', e)
        #
        led.off()
        #
        msg = str(e)
        if 'Wrong Password' in msg:
            detail = 'Wrong Password'
        elif 'AP Not Found' in msg:
            detail = 'AP Not Found'
        elif 'Connect Failed' in msg:
            detail = 'Connect Failed'
        else:
            detail = 'Wi-Fi Timeout'
        #
        show_lines(ssd1306, 'Wi-Fi Error', [
            detail,
            'check SSID/PW',
            '2.4GHz only!',
        ])

# MAIN
if __name__ == '__main__':
    main()
