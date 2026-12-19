try:
  import usocket as socket
except:
  import socket
import network
import esp
esp.osdebug(None)
import uos
import ujson
import sys
import os
import machine
import ubinascii
try:
  import _thread
  _config_lock = _thread.allocate_lock()
except Exception:
  _config_lock = None

SSID = 'AP-M5DiabConf'
PASSWORD = '123456789'
CONFIG = 'config'
CONFIG_FILE = 'config.json'
INT_FIELDS = ('min', 'max', 'emergencyMin', 'emergencyMax', 'beeper', 'oldData', 'oldDataEmergenc', 'brightness', 'screen-mode', 'config')

DEFAULT_CONFIG = {
    "config": 0,
    "brightness": 1,
    "screen-mode": 0,
    "api-endpoint": "https://www.gms-world.net/s/diabetes/1/api/v1",
    "api-token": "",
    "locale":"",
    "min": 75,
    "max": 180,
    "emergencyMin": 55,
    "emergencyMax": 250, 
    "timezone":"+02:00",
    "beeper": 0,
    "beeperStartTime": "00:00:00",
    "beeperEndTime": "23:59:59",
    "oldData": 15,
    "oldDataEmergenc": 1440,
    "wifi": []
}

ipconfig = None

def xor_data(data):
  try:
    key = machine.unique_id()
  except:
    key = b'fallback_key'
  
  if isinstance(data, str):
    data = data.encode()
  
  l_key = len(key)
  res = bytearray(len(data))
  for i in range(len(data)):
    res[i] = data[i] ^ key[i % l_key]
  return res

def encode_val(val):
  if not val: return ""
  try:
    return ubinascii.hexlify(xor_data(val)).decode()
  except:
    return val

def decode_val(val):
  if not val: return ""
  try:
    return xor_data(ubinascii.unhexlify(val)).decode()
  except:
    return val

def saveConfigFile(config):
  if _config_lock is not None:
    _config_lock.acquire()
  try:
    encoded_config = ujson.loads(ujson.dumps(config))
    
    if "api-token" in encoded_config:
      encoded_config["api-token"] = encode_val(encoded_config["api-token"])
      
    if "wifi" in encoded_config:
      for entry in encoded_config["wifi"]:
        if "password" in entry:
          entry["password"] = encode_val(entry["password"])

    tmp_file = CONFIG_FILE + '.tmp'
    with open(tmp_file, 'w') as confFile:
      ujson.dump(encoded_config, confFile)
    try:
      os.rename(tmp_file, CONFIG_FILE)
    except OSError:
      try:
        os.remove(CONFIG_FILE)
      except OSError:
        pass
      os.rename(tmp_file, CONFIG_FILE)
    print("Successfully saved config file")
  except Exception as e:
    sys.print_exception(e)
  finally:
    if _config_lock is not None:
      _config_lock.release()

def _default_config_copy():
  return ujson.loads(ujson.dumps(DEFAULT_CONFIG))

def readConfigFile():
  try:
    config = {}
    if CONFIG_FILE in os.listdir():
      with open(CONFIG_FILE, 'r') as confFile:
         config = ujson.loads(confFile.read())
    else:
      return _default_config_copy()

    if "api-token" in config:
      config["api-token"] = decode_val(config["api-token"])
      
    if "wifi" not in config or not isinstance(config["wifi"], list):
      config["wifi"] = []
    for entry in config["wifi"]:
      if "password" in entry:
        entry["password"] = decode_val(entry["password"])
          
    return config
  except Exception as e:
    sys.print_exception(e) 
    return _default_config_copy()

def randstr(length=20):
  source = 'abcdefghijklmnopqrstuvwxyz1234567890'
  return ''.join([source[x] for x in [(uos.urandom(1)[0] % len(source)) for _ in range(length)]])

def readHtmlFile(filename):
  try:
    with open(filename, 'r') as htmlFile:
      html = htmlFile.read()
    return html
  except Exception as e:
    sys.print_exception(e) 
    return "<html><body>Error loading page</body></html>"
  
def readHtmlConfigFile(filename):
  try:
    with open(filename, 'r') as htmlFile:
      html = htmlFile.read()
    config = readConfigFile()
    
    ignore = ["config","brightness","screen-mode","beeper","locale", "wifi"]
    if config.get("beeper") == 0:
      config["beeper_disabled"] = "selected"
      config["beeper_enabled"] = ""
    else:
      config["beeper_enabled"] = "selected"
      config["beeper_disabled"] = ""    
    
    for key, value in config.items():
      if key in ignore:
        continue
      placeholder = "{{" + key + "}}"
      if placeholder in html:
        html = html.replace(placeholder, str(value))
    
    wifi_json = ujson.dumps(config.get("wifi", []))
    html = html.replace("{{wifi_json}}", wifi_json)
    
    return html
  except Exception as e:
    sys.print_exception(e)
    return "<html><body>Error loading page</body></html>"  

def unquote(string):
    if not string:
        return b''

    if isinstance(string, str):
        string = string.encode('utf-8')

    string = string.replace(b'+', b' ')
    bits = string.split(b'%')
    if len(bits) == 1:
        return string

    res = bytearray(bits[0])
    append = res.append
    extend = res.extend

    for item in bits[1:]:
        try:
            if len(item) >= 2:
                append(int(item[:2], 16))
                extend(item[2:])
            else:
                extend(b'%')
                extend(item)
        except ValueError:
            extend(b'%')
            extend(item)

    return bytes(res)

def _read_http_request(conn, max_bytes=8192):
    try:
        conn.settimeout(3)
    except Exception:
        pass
    data = b''
    header_end = -1
    content_length = 0
    while len(data) < max_bytes:
        try:
            chunk = conn.recv(1024)
        except Exception:
            break
        if not chunk:
            break
        data += chunk
        if header_end == -1:
            header_end = data.find(b'\r\n\r\n')
            if header_end != -1:
                headers_str = data[:header_end].decode('utf-8', 'ignore')
                for line in headers_str.split('\r\n')[1:]:
                    if line.lower().startswith('content-length:'):
                        try:
                            content_length = int(line.split(':', 1)[1].strip())
                        except ValueError:
                            content_length = 0
                        break
        if header_end != -1:
            body_len = len(data) - (header_end + 4)
            if body_len >= content_length:
                break
    return data

def parse_form_body(body_str):
    entries = body_str.split('&') if body_str else []
    wifi_ssids = []
    wifi_passwords = []
    config = {}

    for entry in entries:
        if '=' not in entry:
            continue
        k, v = entry.split('=', 1)
        key = unquote(k).decode('utf-8', 'ignore')
        value = unquote(v).decode('utf-8', 'ignore')
        if key == 'ssid':
            wifi_ssids.append(value)
        elif key == 'wifi_password':
            wifi_passwords.append(value)
        else:
            if key in INT_FIELDS:
                try:
                    value = int(value)
                except ValueError:
                    pass
            config[key] = value

    config["wifi"] = []
    for i in range(len(wifi_ssids)):
        if wifi_ssids[i]:
            config["wifi"].append({
                "ssid": wifi_ssids[i],
                "password": wifi_passwords[i] if i < len(wifi_passwords) else ""
            })
    return config

def open_access_point(successCallback):

  ap = network.WLAN(network.AP_IF)
  ap.active(True)
  ssid = SSID + "-" + randstr(5)
  ap.config(essid=ssid, password=PASSWORD)
  ap.config(max_clients=1) 

  while ap.active() == False:
    pass
  
  ipconfig = ap.ifconfig()

  print('AP config: ' + str(ipconfig))

  s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
  s.bind(('', 80))
  s.listen(5)

  configHtml = readHtmlConfigFile('config.html')
  successHtml = readHtmlFile('success.html')

  print('Web server is running on port 80')

  while True:
    conn, addr = s.accept()
    print('Got a connection from %s' % str(addr))
    try:
      request = _read_http_request(conn)
      contentStr = request.decode('utf-8', 'ignore')
      splittedRequest = contentStr.split()
      if len(splittedRequest) < 2:
          continue
      rmethod = splittedRequest[0]
      rurl = splittedRequest[1]
      print('HTTP %s %s' % (rmethod, rurl))
    
      conn.send('HTTP/1.1 200 OK\r\n')
      conn.send('Content-Type: text/html\r\n')
      conn.send('Connection: close\r\n\r\n')

      if rurl.find("/config") != -1:
        body_sep = contentStr.find('\r\n\r\n')
        configParams = contentStr[body_sep + 4:] if body_sep != -1 else ''
        config = parse_form_body(configParams)
        for k in config:
          if k not in ('api-token', 'wifi'):
            print("Saved config parameter " + k)
        for w in config.get("wifi", []):
          print("Saved wifi: " + w["ssid"])

        config[CONFIG] = 1
        config["brightness"] = 1
        config["screen-mode"] = 0
        saveConfigFile(config)   
        
        successCallback()
        conn.send(successHtml)   
      else: 
        conn.send(configHtml)
    except Exception as e:
      sys.print_exception(e)
    finally:
      conn.close()