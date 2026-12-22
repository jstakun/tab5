#UiFlow2 https://uiflow-micropython.readthedocs.io/en/develop/

import M5
import gc
import os
import ntptime
from hardware import WDT, I2C, Pin
import machine
import requests2
import math
import time
import network
import sys
import _thread
import utime
from collections import OrderedDict
import re
import ap
import ujson
from unit import ENVUnit, RGBUnit

TIMEZONE_RE = re.compile(r"^GMT[+-]((0?[0-9]|1[0-1]):([0-5][0-9])|12:00)$")

SGV_LABEL = "mg/dL"
HPA_LABEL = "hPa"
HUMIDITY_LABEL = "%h"
TEMPC_LABEL = "C"

EMERGENCY_PAUSE_INTERVAL = 1800  #sec = 30 mins
MAX_BEEPER_VOLUME = 112 # Keep maximum beeper volume capped at 112/255
LOW_BEEPER_REPEAT_SEC = 60 # Repeat urgent-low pattern every 60s until acknowledged or resolved
MODES = ["full_all", "full_date", "full_battery", "basic", "flip_full_all", "flip_full_date", "flip_full_battery", "chart", "flip_chart"]
SGVDICT_FILE = 'sgvdict.txt'
RESPONSE_FILE = 'response.json'
STATS_INTERVALS = (1, 7, 30, 90)
STATS_REFRESH_INTERVALS = {1: 900, 7: 900, 30: 3600, 90: 14400} # 15m / 15m / 1h / 4h
NTP_RESYNC_INTERVAL_SEC = 86400 # Re-sync RTC with NTP once every 24 hours
NTP_HOSTS = ("0.pool.ntp.org", "1.pool.ntp.org", "2.pool.ntp.org", "3.pool.ntp.org", "pool.ntp.org")
ERROR_LOG_FILE = 'error.log'
MAX_ERROR_LOG_BYTES = 16384
BACKEND_STALL_TIMEOUT_SEC = 360 # Reboot if backendMonitor stalls > 6 minutes
BRIGHTNESS_LEVELS = (1, 8, 20, 45, 90, 150, 210, 255)
TOP_PANEL_BOTTOM_Y = 204
BOTTOM_PANEL_DEFAULT_Y = 552
SEPARATOR_THICKNESS = 5
POLL_INTERVAL_SEC = 60 # 1-minute interval for maintenance / offline polling
REQUEST_TIMEOUT_SEC = 10 # Fast HTTP request timeout
EXPECTED_INTERVAL_SEC = 300 # Expected SGV reading arrival interval (5 minutes)
LEAD_TIME_SEC = 5 # Wake up 5s before expected arrival for targeted poll
ARRIVAL_WINDOW_OVERDUE_MAX_SEC = 90 # Switch from long-poll to 60s GET after 90s overdue (1h warmup / 24h outage)
BACKFILL_RECOVERY_GAP_SEC = 600 # Invalidate stats cache when recovering after >10 min sensor gap
TARGET_TIMEOUT_SEC = 25 # Short wait timeout for arrival window request
STATS_COOLDOWN_SEC = 2 # Brief pause + GC between entries.json and stats.json TLS handshakes
WIFI_RESET_FAILURE_THRESHOLD = 5 # Reset WiFi after 5 consecutive transport failures
REBOOT_FAILURE_THRESHOLD = 10 # Hard reboot if WiFi reset fails to restore connectivity
HW_WDT_TIMEOUT_MS = 120000 # 2-minute hardware watchdog timeout
MAX_SAVED_ENTRIES = 10
YEAR = 2025
SCREEN_WIDTH = 1280
SCREEN_HEIGHT = 720
MIN_SWIPE_DIST = 250  # Minimum distance in pixels to count as a swipe
AP_HOLD_FRAMES = 30   # 3.0s hold (30 x 100ms) on battery area to enter AP config mode

SHOW_SECONDS = False
RESET_BRIGHTNESS_AT_STARTUP = True
MUCH_TOO_OLD_DATA = 70 #mins

#M5.Display.COLOR
#Decimal = (Red × 65536) + (Green × 256) + Blue
DARKGREY = 8421504 # 128 × 65536 + 128 × 256 + 128  
SEPARATOR_GREY = 6316128 # 96 × 65536 + 96 × 256 + 96 (solid medium grey 5px bar)
ORANGE = 10050560 # 153 × 65536 + 92 × 256 + 0
RED = 8388608 # 128 x 65536 + 0 × 256 + 0
DARKGREEN = 16384 # 0 x 65536 + 64 x 256 + 0

drawScreenLock = _thread.allocate_lock()

prevStr = {}
FONT72_SCALE = 1.0
CLOCK_TEXT_SIZE = 2.6
CLOCK_SEC_TEXT_SIZE = 2.2
SGV_TEXT_SIZE = 4.6
SGV_TEXT_SIZE_Y = 5.5
SGV_UNIT_SIZE = 1.1
DIFF_TEXT_SIZE = 2.0
BOTTOM_VAL_SIZE = 2.15
statsCache = {1: None, 7: None, 30: None, 90: None}
lastStatsFetch = {1: 0, 7: 0, 30: 0, 90: 0}
lastStatsDay = {1: None, 7: None, 30: None, 90: None}
lastNtpSync = 0
lastBackendHeartbeat = 0
wakeBackend = False
LOCAL_REFRESH_INTERVAL_SEC = 60 # Redraw freshness bar/age locally (no network) every minute
bottomModes = ["1d", "7d", "30d", "90d"]
bottomModeIdx = 0
bottomPanelY = BOTTOM_PANEL_DEFAULT_Y
bottomPanelDirty = False
envRefreshDirty = False
envLock = _thread.allocate_lock()
envUnit = None
tempStr = "--"
pressureStr = "---"
humidityStr = "--"
envConsecutiveErrors = 0
modeChangeDirty = False
configSaveDirty = False
swipeRestartDirty = False
inApMode = False
shuttingDown = False
lastNoNetwork = False
consecutiveTransportFailures = 0
hw_wdt = None
emergencyType = None

def tryAcquireDrawLock():
  try:
    return drawScreenLock.acquire(0)
  except TypeError:
    try:
      return drawScreenLock.acquire(False)
    except Exception:
      return False

def getBatteryLevel():
  v = M5.Power.getBatteryVoltage()
  l = M5.Power.getBatteryLevel()
  ic = M5.Power.isCharging()
  c = M5.Power.getBatteryCurrent()
  #print(f"Voltage: {v}mV, Level: {l}%, Charging: {ic}, Current: {c}")
  if 5800 < v < 8500 and abs(c) > 10:
    return l
  else:
    return 101 #no battery present

def isOlderThan(date_str, mins, now_seconds, print_time=False): 
  the_date = getDateTuple(date_str)
  the_date_seconds = utime.mktime(the_date)
  #print("Date: " + str(the_date) + " - " + str(the_date_seconds) + ", Now: " + str(now_seconds))
  diff = (now_seconds - the_date_seconds)
  if print_time:
     printTime(diff, prefix='Entry read', suffix='ago')
  return (diff > (60 * mins) and getBatteryLevel() >= 5)  

def getDateTuple(date_str):
  parts = date_str.strip().split('T')
  [yyyy, mm, dd] = [int(i) for i in parts[0].split('-')]
  time_part = parts[1].rstrip('Z')
  if '+' in time_part:
    time_part = time_part.split('+', 1)[0]
  elif '-' in time_part:
    time_part = time_part.split('-', 1)[0]
  if '.' in time_part:
    time_part = time_part.split('.', 1)[0]
  [HH, MM, SS] = [int(i) for i in time_part.split(':')]
  return (yyyy, mm, dd, HH, MM, SS, 0, 0)

def sortEntriesDescending(entries_list):
  if not entries_list or len(entries_list) <= 1:
    return entries_list
  try:
    return sorted(entries_list, key=lambda e: utime.mktime(getDateTuple(e["date"])), reverse=True)
  except Exception as e:
    sys.print_exception(e)
    return entries_list

def printTime(seconds, prefix='', suffix=''):
  m, s = divmod(seconds, 60)
  h, m = divmod(m, 60)
  print(prefix + ' {:02d}:{:02d}:{:02d} '.format(h, m, s) + suffix)  

def saveResponseFile():
  global response
  with open(RESPONSE_FILE, 'w') as responseFile:
    ujson.dump(response, responseFile) 
 
def readResponseFile():
  global response
  try:
    with open(RESPONSE_FILE, 'r') as responseFile:
      response = ujson.loads(responseFile.read())
  except Exception as e:
    sys.print_exception(e)
    saveError(e)
    response = None

def saveStatsFile(filename, data):
  if data is None:
    return
  try:
    with open(filename, 'w') as statsFile:
      ujson.dump(data, statsFile)
  except Exception as e:
    sys.print_exception(e)

def readStatsFile(filename):
  try:
    with open(filename, 'r') as statsFile:
      data = ujson.loads(statsFile.read())
      if isinstance(data, dict) and "error" not in data:
        return data
  except Exception:
    pass
  return None

def statsFilename(interval):
  return f"stats{interval}d.json"

def getBottomMode():
  global bottomModes, bottomModeIdx
  if not bottomModes:
    return "1d"
  return bottomModes[bottomModeIdx % len(bottomModes)]

def getBottomInterval():
  m = getBottomMode()
  if m.endswith("d"):
    try:
      return int(m[:-1])
    except ValueError:
      pass
  return None

def cycleBottomMode():
  global bottomModes, bottomModeIdx, wakeBackend, envRefreshDirty
  if len(bottomModes) > 1:
    bottomModeIdx = (bottomModeIdx + 1) % len(bottomModes)
  if getBottomMode() == "weather":
    envRefreshDirty = True
  iv = getBottomInterval()
  if iv is not None:
    if statsCache.get(iv) is None or (utime.time() - lastStatsFetch.get(iv, 0)) >= STATS_REFRESH_INTERVALS.get(iv, 3600):
      wakeBackend = True # Fetch missing/stale stats right away instead of waiting for next 5-min cycle
  return getBottomMode()
    
def saveSgvFile(sgvdict):
  items = []
  for key in sgvdict:
    items.append(str(key) + ':' + str(sgvdict[key]))
  content = '\n'.join(items)
  with open(SGVDICT_FILE, 'w') as file:
    file.write(content)

def readSgvFile():
  d = OrderedDict()
  try: 
    with open(SGVDICT_FILE, 'r') as f:
      sgvFile = f.read()
    if sgvFile != None:
      entries = sgvFile.split('\n')
      for entry in entries:
        if ":" in entry:
          [s, v] = [int(i) for i in entry.split(':')]
          d.update({s: v})   
  except Exception as e:
    sys.print_exception(e)
    saveError(e)
  return d 

def saveError(e, context=None):
  try:
    mode_flag = 'a'
    try:
      if os.stat(ERROR_LOG_FILE)[6] >= MAX_ERROR_LOG_BYTES:
        mode_flag = 'w'
    except OSError:
      mode_flag = 'w'
    mem_str = ""
    try:
      mem_str = " mem_free=" + str(gc.mem_free())
    except Exception:
      pass
    with open(ERROR_LOG_FILE, mode_flag) as file:
      header = "--- " + str(utime.time()) + mem_str
      if context:
        header += " [" + str(context) + "]"
      file.write(header + " ---\n")
      if isinstance(e, Exception):
        sys.print_exception(e, file)
      else:
        file.write(str(e) + "\n")
  except Exception:
    pass

def _feedWdt():
  if hw_wdt is not None:
    try:
      hw_wdt.feed()
    except Exception:
      pass

def syncNtpTime(max_attempts=10):
  for attempt in range(max_attempts):
    _feedWdt()
    host = NTP_HOSTS[attempt % len(NTP_HOSTS)]
    try:
      if not network.WLAN(network.STA_IF).isconnected():
        connectToWifi(printText=False)
      ntptime.host = host
      ntptime.settime()
      now_dt = getRtcDatetime()
      print("NTP synced via", host, now_dt)
      return now_dt
    except Exception as e:
      print("NTP attempt", attempt + 1, "failed on", host, ":", e)
      time.sleep(2)
  return None

def persistEntries():
  global response, sgvDict
  saveResponseFile()
  d = OrderedDict()
  seconds = -1
  for index, entry in enumerate(response):
    the_date = getDateTuple(entry['date'])  
    seconds = utime.mktime(the_date)
    d.update({seconds: entry['sgv']})
  
  dictLen = len(d)  
  for key in sgvDict:
    if key < seconds and dictLen < MAX_SAVED_ENTRIES:
       d.update({key: sgvDict[key]})
    elif dictLen >= MAX_SAVED_ENTRIES:
      break  
    dictLen = len(d)

  sgvDict = d
  saveSgvFile(d)
  print('\nPersisted ' + str(dictLen) + " sgv entries")

def checkBeeper():
  global USE_BEEPER, BEEPER_START_TIME, BEEPER_END_TIME, secondsDiff
  try:   
    if (USE_BEEPER == 1 and getBatteryLevel() >= 5):
      d = utime.localtime(0)
      now_datetime = utime.localtime(utime.time()) 
      if now_datetime[0] < YEAR:
        raise ValueError('Invalid datetime: ' + str(now_datetime))
      now = utime.mktime((now_datetime[0], now_datetime[1], now_datetime[2], now_datetime[3], now_datetime[4], now_datetime[5],0,0))
      localtime = utime.localtime(now + secondsDiff)
      
      c = list(d)
      c[3] = localtime[3]
      c[4] = localtime[4]
      c[5] = localtime[5]

      d1 = list(d)
      [HH, MM, SS] = [int(i) for i in BEEPER_START_TIME.split(':')]
      d1[3] = HH
      d1[4] = MM
      d1[5] = SS

      d2 = list(d)
      [HH, MM, SS] = [int(i) for i in BEEPER_END_TIME.split(':')]
      d2[3] = HH
      d2[4] = MM
      d2[5] = SS

      #print("Compare start: " + str(d1) + ", end: " + str(d2) + ", current: " + str(c))
      
      if tuple(d1) < tuple(d2):
         #d1 start | current | d2 end 
         return tuple(c) > tuple(d1) and tuple(c) < tuple(d2)
      else:
         # current | d2 end | or | d1 start | current 
         return tuple(c) > tuple(d1) or tuple(c) < tuple(d2)
    else:
      return False 
  except Exception as e:
    sys.print_exception(e)
    saveError(e)
    return False   

def getRtcDatetime():
  now_datetime = None
  for i in range(3):
    now_datetime = utime.localtime(utime.time())
    if now_datetime[0] >= YEAR:
      return now_datetime
  raise ValueError('Invalid datetime: ' + str(now_datetime))

# gui methods ----

def printCenteredText(msg, mode, font=M5.Display.FONTS.DejaVu72, backgroundColor=M5.Display.COLOR.BLACK, textColor=M5.Display.COLOR.WHITE, clear=True):  
  if mode >= 4:
    M5.Display.setRotation(3)
  else:        
    M5.Display.setRotation(1)
    
  if clear:
    M5.Display.clear(backgroundColor)
        
  M5.Display.setFont(font)
  if font == M5.Display.FONTS.DejaVu72:
    M5.Display.setTextSize(FONT72_SCALE)
  else:
    M5.Display.setTextSize(1)
    
  if backgroundColor is None:
    M5.Display.setTextColor(textColor)
  else:
    M5.Display.setTextColor(textColor, backgroundColor)
    
  w = M5.Display.textWidth(msg)
  f = M5.Display.fontHeight()
  x = int((SCREEN_WIDTH-w)/2)
  y = int((SCREEN_HEIGHT-f)/2)

  M5.Display.drawString(msg, x, y)
  M5.Display.setTextSize(1)

def printText(msg, x, y, font=None, backgroundColor=M5.Display.COLOR.BLACK, textColor=DARKGREY, rotate=-1, silent=False):
  if rotate > 0:
    M5.Display.setRotation(rotate)  
    
  if font != None:       
    M5.Display.setFont(font)

  #TODO set different text color depending on screen brightness  
    
  if backgroundColor is None:
    M5.Display.setTextColor(textColor)
  else:
    M5.Display.setTextColor(textColor, backgroundColor)
    
  M5.Display.drawString(msg, x, y)
  
  if not silent:
    print("Printing " + msg)

def drawArrow(cx, cy, radius=60, angle_degrees=0, color=DARKGREY, is_double=False):
    """
    Draws a polished arrow centered on (cx, cy).
    """
    # Base radius for length calculations
    r = radius + 16
    
    if is_double:
        tri_h = r * 0.7
        tri_w = r * 0.9
        stem_l = r * 0.4
        stem_w = r * 0.3
        
        # Head 1 tip at off1, Head 2 tip at off2
        # For 50% overlap: off2 = off1 - 0.5 * tri_h
        off1 = r * 0.5
        off2 = off1 - tri_h * 0.5
        offsets = [off1, off2]
        
        # Total span: from (off2 - tri_h - stem_l) to off1
        total_len = off1 - (off2 - tri_h - stem_l)
        shift = off1 - total_len / 2
        circle_r = int(total_len / 2) + 6
    else:
        tri_h = r * 0.75
        tri_w = r * 1.0
        stem_l = r * 0.6
        total_len = tri_h + stem_l
        # Tip is at 'r', end is at 'r - total_len'
        # Shift to center the span on cy
        shift = r - total_len / 2
        circle_r = int(total_len / 2) + 6
        stem_w = r * 0.3

    M5.Lcd.fillCircle(cx, cy, circle_r, M5.Display.COLOR.BLACK)
    rad = math.radians(angle_degrees - 90)
    
    def get_rotated(px, py):
        # Subtract shift to center the arrow on the origin before rotation
        px -= shift
        qx = cx + px * math.cos(rad) - py * math.sin(rad)
        qy = cy + px * math.sin(rad) + py * math.cos(rad)
        return int(qx), int(qy)

    if is_double:
        for off in offsets:
            p1 = get_rotated(off, 0)
            p2 = get_rotated(off - tri_h, -tri_w/2)
            p3 = get_rotated(off - tri_h, tri_w/2)
            M5.Lcd.fillTriangle(p1[0], p1[1], p2[0], p2[1], p3[0], p3[1], color)
        # Draw stem from the base of the second arrow
        s_off = offsets[1] - tri_h
        s1 = get_rotated(s_off, -stem_w/2)
        s2 = get_rotated(s_off, stem_w/2)
        s3 = get_rotated(s_off - stem_l, stem_w/2)
        s4 = get_rotated(s_off - stem_l, -stem_w/2)
        M5.Lcd.fillTriangle(s1[0], s1[1], s2[0], s2[1], s3[0], s3[1], color)
        M5.Lcd.fillTriangle(s1[0], s1[1], s3[0], s3[1], s4[0], s4[1], color)
    else:
        p1 = get_rotated(r, 0)
        p2 = get_rotated(r - tri_h, -tri_w/2)
        p3 = get_rotated(r - tri_h, tri_w/2)
        M5.Lcd.fillTriangle(p1[0], p1[1], p2[0], p2[1], p3[0], p3[1], color)
        s_off = r - tri_h
        s1 = get_rotated(s_off, -stem_w/2)
        s2 = get_rotated(s_off, stem_w/2)
        s3 = get_rotated(s_off - stem_l, stem_w/2)
        s4 = get_rotated(s_off - stem_l, -stem_w/2)
        M5.Lcd.fillTriangle(s1[0], s1[1], s2[0], s2[1], s3[0], s3[1], color)
        M5.Lcd.fillTriangle(s1[0], s1[1], s3[0], s3[1], s4[0], s4[1], color)

def drawSeparatorLine(y_pos):
  M5.Display.fillRect(20, y_pos - int(SEPARATOR_THICKNESS / 2), SCREEN_WIDTH - 40, SEPARATOR_THICKNESS, SEPARATOR_GREY)

def printLocaltime(mode, secondsDiff, localtime=None, useLock=False, silent=False, firstRun=False):
  global prevStr
  try: 
    if localtime == None:
      now_datetime = getRtcDatetime()
      now = utime.mktime((now_datetime[0], now_datetime[1], now_datetime[2], now_datetime[3], now_datetime[4], now_datetime[5],0,0))  + secondsDiff
      localtime = utime.localtime(now)
    h, m, s = localtime[3:6]
    timeStr = f"{h:02d}:{m:02d}"
    if SHOW_SECONDS:
      timeStr += f":{s:02d}"
    if not firstRun and ("timeStr" not in prevStr or prevStr["timeStr"] != timeStr):
      locked = False
      if not useLock:
        locked = tryAcquireDrawLock()
      if locked or useLock:
        try:
          M5.Display.setFont(M5.Display.FONTS.DejaVu72)  
          M5.Display.setTextSize(CLOCK_SEC_TEXT_SIZE if SHOW_SECONDS else CLOCK_TEXT_SIZE)
          w = M5.Display.textWidth(timeStr)
          f = M5.Display.fontHeight()
          # Visually center clock strictly above the top separator so it never covers the line
          y = max(2, min(TOP_PANEL_BOTTOM_Y - f - 5, int((TOP_PANEL_BOTTOM_Y - f) / 2) + int(f * 0.03)))
          x = int((SCREEN_WIDTH-w)/2)
          clear_h = TOP_PANEL_BOTTOM_Y - 3
          geom = (y, f)
          prev_geom = prevStr.get("clockGeom")
          if prev_geom is None or prev_geom[2] != geom:
            # First draw / size change: clear the full clock area once
            M5.Display.fillRect(0, 0, SCREEN_WIDTH - 170, clear_h, M5.Display.COLOR.BLACK)
          else:
            # Flicker-free update: the opaque text cell overwrites its own area,
            # only erase the leftover strips outside the new text extents
            px0, px1 = prev_geom[0], prev_geom[1]
            if px0 < x:
              M5.Display.fillRect(px0, 0, x - px0, clear_h, M5.Display.COLOR.BLACK)
            if px1 > x + w:
              M5.Display.fillRect(x + w, 0, px1 - (x + w), clear_h, M5.Display.COLOR.BLACK)
          printText(timeStr, x, y, silent=silent)  
          prevStr["clockGeom"] = (x, x + w, geom)
          prevStr["timeStr"] = timeStr
        finally:
          M5.Display.setTextSize(1)
          if not useLock and locked:
            drawScreenLock.release()
  except Exception as e:
    sys.print_exception(e)
    saveError(e)

def printBatteryLevel(useLock=False, silent=False):
  global prevStr
  try:
    batteryLevel = getBatteryLevel()
    if batteryLevel < 0: batteryLevel = 0 
    elif batteryLevel > 100: batteryLevel = 100 
    isCharging = M5.Power.isCharging()

    if "batteryLevel" not in prevStr or "isCharging" not in prevStr or prevStr["batteryLevel"] != batteryLevel or prevStr.get("isCharging") != isCharging:
      locked = False
      if not useLock:
        locked = tryAcquireDrawLock()
      
      if locked or useLock:
        try:
          batteryLevelStr = f"{batteryLevel}%"
          M5.Display.setFont(M5.Display.FONTS.DejaVu40)  
          M5.Display.setTextSize(0.95)
          w = M5.Display.textWidth(batteryLevelStr) 
          fh = M5.Display.fontHeight()
          y = TOP_PANEL_BOTTOM_Y - fh - 10
          wo = M5.Display.textWidth("100%")
          
          # Dynamically center indicator to the current text width
          bar_w = 24
          x = int(SCREEN_WIDTH - w/2 - 20 - bar_w/2)
          
          # Clear generous fixed battery zone strictly above the 5px separator
          leftmost_x = min(SCREEN_WIDTH - 165, int(SCREEN_WIDTH - wo - 36))
          M5.Display.fillRect(leftmost_x, 0, SCREEN_WIDTH - leftmost_x, TOP_PANEL_BOTTOM_Y - 3, M5.Display.COLOR.BLACK)

          if batteryLevel <= 20: textcolor=RED
          elif batteryLevel <= 50: textcolor=ORANGE
          else: textcolor=DARKGREY 
          printText(batteryLevelStr, SCREEN_WIDTH-w-20, y, font=M5.Display.FONTS.DejaVu40, textColor=textcolor, silent=silent)
          
          bar_top = 16
          b = max(50, y - bar_top - 12)
          nb = int(b/100*batteryLevel)
          if batteryLevel <= 20: color=RED
          elif batteryLevel <= 50: color=ORANGE
          else: color=DARKGREEN
          
          # Draw frame if charging 
          if isCharging and batteryLevel < 100:
            M5.Display.drawRect(x-5, bar_top-5, bar_w+10, b+10, DARKGREY)
            M5.Display.drawRect(x-4, bar_top-4, bar_w+8, b+8, DARKGREY)
            
          # Draw battery bar
          M5.Display.fillRect(x, bar_top, bar_w, b, DARKGREY)
          M5.Display.fillRect(x, bar_top+b-nb, bar_w, nb, color)
          prevStr["batteryLevel"] = batteryLevel
          prevStr["isCharging"] = isCharging
        finally:
          M5.Display.setTextSize(1)
          if not useLock and locked:
            drawScreenLock.release()
  except Exception as e:
    sys.print_exception(e)
    saveError(e)

def refreshEnvValues(allow_reinit=True):
  global i2c0, envUnit, tempStr, pressureStr, humidityStr, envConsecutiveErrors
  if envUnit is None:
    return tempStr, pressureStr, humidityStr
  if not envLock.acquire(0):
    return tempStr, pressureStr, humidityStr
  try:
    for attempt in range(2 if allow_reinit else 1):
      try:
        t_str = "%.0f" % envUnit.read_temperature()
        p_str = "%.0f" % envUnit.read_pressure()
        h_str = "%.0f" % envUnit.read_humidity()
        tempStr, pressureStr, humidityStr = t_str, p_str, h_str
        envConsecutiveErrors = 0
        return tempStr, pressureStr, humidityStr
      except Exception as e:
        sys.print_exception(e)
        if attempt == 0 and allow_reinit:
          try:
            time.sleep(0.05)
            i2c0 = I2C(0, scl=Pin(54), sda=Pin(53), freq=40000)
            envUnit = ENVUnit(i2c=i2c0, type=3)
          except Exception as re_err:
            sys.print_exception(re_err)
            break
    envConsecutiveErrors += 1
    if envConsecutiveErrors >= 5:
      tempStr, pressureStr, humidityStr = "--", "---", "--"
  finally:
    envLock.release()
  return tempStr, pressureStr, humidityStr

def readEnvValues():
  return refreshEnvValues(allow_reinit=True)

def drawBottomPanel(useLock=False, noNetwork=False, forceClear=False, refreshEnv=False):
  global prevStr, mode, bottomPanelY, bottomPanelDirty, tempStr, pressureStr, humidityStr, statsCache, MIN, MAX

  current_mode = getBottomMode()
  if current_mode == "weather":
    if refreshEnv:
      refreshEnvValues(allow_reinit=True)
    stateKey = ("weather", tempStr, pressureStr, humidityStr)
  else:
    interval = getBottomInterval()
    data = statsCache.get(interval) if interval is not None else None
    readings = data.get("readings", 0) if isinstance(data, dict) else 0
    metrics = data.get("cgmMetrics") if isinstance(data, dict) else None
    if readings > 0 and isinstance(metrics, dict):
      tir_val = metrics.get("timeInRangePct")
      avg_val = data.get("avgSgv")
      cv_val = metrics.get("cvPct")
      tirStr = str(int(round(tir_val))) if tir_val is not None else "--"
      avgStr = str(int(round(avg_val))) if avg_val is not None else "---"
      cvStr = str(int(round(cv_val))) if cv_val is not None else "--"

      if noNetwork:
        tirColor = DARKGREY
        avgColor = DARKGREY
        cvColor = DARKGREY
      else:
        if tir_val is None: tirColor = DARKGREY
        elif tir_val >= 70.0: tirColor = DARKGREEN
        elif tir_val >= 50.0: tirColor = ORANGE
        else: tirColor = RED

        if avg_val is None: avgColor = DARKGREY
        elif avg_val < MIN: avgColor = RED
        elif avg_val <= MAX: avgColor = DARKGREEN
        else: avgColor = ORANGE

        if cv_val is None: cvColor = DARKGREY
        elif cv_val <= 36.0: cvColor = DARKGREEN
        else: cvColor = ORANGE
    else:
      tirStr = "--"
      avgStr = "---"
      cvStr = "--"
      tirColor = DARKGREY
      avgColor = DARKGREY
      cvColor = DARKGREY

    stateKey = (current_mode, tirStr, avgStr, cvStr, tirColor, avgColor, cvColor, readings, noNetwork)

  if not forceClear and prevStr.get("bottomPanel") == stateKey:
    return

  locked = False
  if not useLock:
    locked = tryAcquireDrawLock()
    if not locked:
      bottomPanelDirty = True
      return

  if locked or useLock:
    try:
      rotate = 3 if mode >= 4 else 1
      M5.Display.setRotation(rotate)

      clear_y = bottomPanelY - 2
      M5.Display.fillRect(0, clear_y, SCREEN_WIDTH, SCREEN_HEIGHT - clear_y, M5.Display.COLOR.BLACK)
      drawSeparatorLine(bottomPanelY)

      y_base = bottomPanelY + 5
      val_size = BOTTOM_VAL_SIZE
      M5.Display.setFont(M5.Display.FONTS.DejaVu72)
      M5.Display.setTextSize(val_size)
      f_val = M5.Display.fontHeight()
      y_val = max(y_base + 2, min(SCREEN_HEIGHT - f_val - 2, y_base + int((SCREEN_HEIGHT - y_base - f_val) / 2) + int(f_val * 0.03)))

      if current_mode == "weather":
        M5.Display.setFont(M5.Display.FONTS.DejaVu40)
        M5.Display.setTextSize(1.55)
        fh_u = M5.Display.fontHeight()
        fy_unit = y_val + int(f_val * 0.82) - int(fh_u * 0.82)
        w_hpa = M5.Display.textWidth(HPA_LABEL)
        w_hum_u = M5.Display.textWidth(HUMIDITY_LABEL)

        # Left: temperature
        M5.Display.setFont(M5.Display.FONTS.DejaVu72)
        M5.Display.setTextSize(val_size)
        w = M5.Display.textWidth(tempStr)
        printText(tempStr, 20, y_val, silent=True)
        M5.Display.setTextSize(1.55)
        printText(TEMPC_LABEL, 20 + w + 4, fy_unit, font=M5.Display.FONTS.DejaVu40, silent=True)

        # Center: pressure
        M5.Display.setFont(M5.Display.FONTS.DejaVu72)
        M5.Display.setTextSize(val_size)
        w = M5.Display.textWidth(pressureStr)
        px = int((SCREEN_WIDTH - (w + 6 + w_hpa)) / 2)
        printText(pressureStr, px, y_val, silent=True)
        M5.Display.setTextSize(1.55)
        printText(HPA_LABEL, px + w + 6, fy_unit, font=M5.Display.FONTS.DejaVu40, silent=True)

        # Right: humidity
        M5.Display.setFont(M5.Display.FONTS.DejaVu72)
        M5.Display.setTextSize(val_size)
        w = M5.Display.textWidth(humidityStr)
        hx = SCREEN_WIDTH - 20 - (w + 6 + w_hum_u)
        printText(humidityStr, hx, y_val, silent=True)
        M5.Display.setTextSize(1.55)
        printText(HUMIDITY_LABEL, hx + w + 6, fy_unit, font=M5.Display.FONTS.DejaVu40, silent=True)
      else:
        # Stacked two-line label metrics in DejaVu40 (textSize=1.2)
        lbl_size = 1.2
        M5.Display.setFont(M5.Display.FONTS.DejaVu40)
        M5.Display.setTextSize(lbl_size)
        fh_lbl = M5.Display.fontHeight()
        lbl_top_y = y_val + int((f_val - (2 * fh_lbl + 6)) / 2)
        lbl_bot_y = lbl_top_y + fh_lbl + 6

        tir_lbl_top = "TIR"
        tir_lbl_bot = "% " + current_mode
        avg_lbl_top = "AVG"
        avg_lbl_bot = SGV_LABEL
        cv_lbl_top = "CV"
        cv_lbl_bot = "%"

        tir_lbl_w = max(M5.Display.textWidth(tir_lbl_top), M5.Display.textWidth(tir_lbl_bot))
        avg_lbl_w = max(M5.Display.textWidth(avg_lbl_top), M5.Display.textWidth(avg_lbl_bot))
        cv_lbl_w = max(M5.Display.textWidth(cv_lbl_top), M5.Display.textWidth(cv_lbl_bot))

        # Measure big value widths
        M5.Display.setFont(M5.Display.FONTS.DejaVu72)
        M5.Display.setTextSize(val_size)
        w_tir = M5.Display.textWidth(tirStr)
        w_avg = M5.Display.textWidth(avgStr)
        w_cv = M5.Display.textWidth(cvStr)

        # Left slot: Time in Range (TIR % 7d / 1d)
        tir_x = 20
        printText(tirStr, tir_x, y_val, font=M5.Display.FONTS.DejaVu72, textColor=tirColor, silent=True)
        M5.Display.setTextSize(lbl_size)
        printText(tir_lbl_top, tir_x + w_tir + 10, lbl_top_y, font=M5.Display.FONTS.DejaVu40, textColor=DARKGREY, silent=True)
        printText(tir_lbl_bot, tir_x + w_tir + 10, lbl_bot_y, font=M5.Display.FONTS.DejaVu40, textColor=DARKGREY, silent=True)

        # Center slot: Average SGV
        avg_total_w = w_avg + 10 + avg_lbl_w
        avg_x = int((SCREEN_WIDTH - avg_total_w) / 2)
        M5.Display.setTextSize(val_size)
        printText(avgStr, avg_x, y_val, font=M5.Display.FONTS.DejaVu72, textColor=avgColor, silent=True)
        M5.Display.setTextSize(lbl_size)
        printText(avg_lbl_top, avg_x + w_avg + 10, lbl_top_y, font=M5.Display.FONTS.DejaVu40, textColor=DARKGREY, silent=True)
        printText(avg_lbl_bot, avg_x + w_avg + 10, lbl_bot_y, font=M5.Display.FONTS.DejaVu40, textColor=DARKGREY, silent=True)

        # Right slot: Variability (CV %)
        cv_total_w = w_cv + 10 + cv_lbl_w
        cv_x = SCREEN_WIDTH - 20 - cv_total_w
        M5.Display.setTextSize(val_size)
        printText(cvStr, cv_x, y_val, font=M5.Display.FONTS.DejaVu72, textColor=cvColor, silent=True)
        M5.Display.setTextSize(lbl_size)
        printText(cv_lbl_top, cv_x + w_cv + 10, lbl_top_y, font=M5.Display.FONTS.DejaVu40, textColor=DARKGREY, silent=True)
        printText(cv_lbl_bot, cv_x + w_cv + 10, lbl_bot_y, font=M5.Display.FONTS.DejaVu40, textColor=DARKGREY, silent=True)

      M5.Display.setTextSize(1)
      prevStr["bottomPanel"] = stateKey
      bottomPanelDirty = False
    except Exception as e:
      sys.print_exception(e)
      saveError(e)
    finally:
      M5.Display.setTextSize(1)
      if not useLock and locked:
        drawScreenLock.release()

def drawScreen(newestEntry, noNetwork=False, clear=True):
  global response, mode, brightness, emergency, emergencyType, emergencyPause, MIN, MAX, EMERGENCY_MIN, EMERGENCY_MAX, startTime, rgbUnit, secondsDiff, OLD_DATA, OLD_DATA_EMERGENCY, envUnit, humidityStr, pressureStr, tempStr, firstRun, prevStr, bottomPanelY, lastNoNetwork
  
  #1280 x 720
  
  now_datetime = getRtcDatetime()
    
  locked = drawScreenLock.acquire()

  if locked:
   try:
    if firstRun:
      clear = True

    s = utime.time()

    acceleration = M5.Imu.getAccel()
    print("Current acceleration: " + str(acceleration))

    print('Printing screen in ' + MODES[mode] + ' mode')
  
    sgv = newestEntry['sgv']
    sgvStr = str(sgv)
  
    directionStr = newestEntry['direction']
    sgvDateStr = newestEntry['date']
  
    now = utime.mktime((now_datetime[0], now_datetime[1], now_datetime[2], now_datetime[3], now_datetime[4], now_datetime[5],0,0))  + secondsDiff
    
    tooOld = False
    try:
      tooOld = isOlderThan(sgvDateStr, OLD_DATA, now, print_time=True)
    except Exception as e:
      sys.print_exception(e)
      saveError(e)
    #print("Is sgv data older than " + str(OLD_DATA) + " minutes?", tooOld)  

    emergencyNew = False
    emergencyTypeNew = None
  
    if tooOld: backgroundColor=DARKGREY; emergencyNew=False
    elif sgv <= EMERGENCY_MIN:
      backgroundColor=RED
      if utime.time() > emergencyPause and not tooOld:
        emergencyNew = True
        emergencyTypeNew = "low"
    elif sgv >= (MIN-10) and sgv < MIN and directionStr.endswith("Up"): backgroundColor=DARKGREEN; emergencyNew=False
    elif sgv > EMERGENCY_MIN and sgv < MIN: backgroundColor=RED; emergencyNew=False
    elif sgv >= MIN and sgv <= MAX: backgroundColor=DARKGREEN; emergencyNew=False 
    elif sgv > MAX and sgv <= (MAX+10) and directionStr.endswith("Down"): backgroundColor=DARKGREEN; emergencyNew=False
    elif sgv > MAX and sgv <= EMERGENCY_MAX: backgroundColor=ORANGE; emergencyNew=False
    elif sgv > EMERGENCY_MAX:
      backgroundColor=ORANGE
      if utime.time() > emergencyPause and not tooOld:
        emergencyNew = True
        emergencyTypeNew = "high"
  
    #battery level emergency
    batteryLevel = getBatteryLevel()
    if batteryLevel < 0: batteryLevel = 0 
    elif batteryLevel > 100: batteryLevel = 100 

    uptime = utime.time() - startTime  
    if (batteryLevel < 10 and batteryLevel > 0 and uptime > 300) and (utime.time() > emergencyPause) and not M5.Power.isCharging(): 
      emergencyNew = True
      if emergencyTypeNew is None:
        emergencyTypeNew = "battery"

    #old data emergency (no full-screen clear flash on every minute refresh)
    if utime.time() > emergencyPause and isOlderThan(sgvDateStr, OLD_DATA_EMERGENCY, now):
      emergencyNew = True
      if emergencyTypeNew is None:
        emergencyTypeNew = "stale"

    emergency = emergencyNew
    emergencyType = emergencyTypeNew

    if not emergency and rgbUnit != None:
      rgbUnit.set_color(0, M5.Display.COLOR.BLACK)
      rgbUnit.set_color(1, backgroundColor)
      rgbUnit.set_color(2, M5.Display.COLOR.BLACK)

    if not tooOld and directionStr == 'DoubleUp' and sgv+20>=MAX and sgv<MAX: arrowColor = ORANGE
    elif not tooOld and directionStr == 'DoubleUp' and sgv>=MAX: arrowColor = RED
    elif not tooOld and directionStr == 'DoubleDown' and sgv-20<=MIN: arrowColor = RED
    elif not tooOld and directionStr.endswith('Up') and sgv+10>=MAX and sgv<MAX: arrowColor = ORANGE
    elif not tooOld and directionStr.endswith('Down') and sgv-10<=MIN: arrowColor = RED
    else: arrowColor = backgroundColor  

    sgvDiff = 0
    if len(response) > 1: 
       sgvDiff = sgv - response[1]['sgv']
       if sgvDiff >= 100: sgvDiff = 99
       elif sgvDiff <= -100: sgvDiff = -99
    sgvDiffStr = f"({'+' if sgvDiff > 0 else ''}{sgvDiff})"

    rotate = 1
    if mode >= 4:
      rotate = 3
    M5.Display.setRotation(rotate)  

    if clear:
      M5.Display.clear(M5.Display.COLOR.BLACK)
      prevStr = {}

    muchTooOld = False
    try:
      muchTooOld = isOlderThan(sgvDateStr, MUCH_TOO_OLD_DATA, now, print_time=True) #older than MUCH_TOO_OLD_DATA mins
    except Exception as e:
      sys.print_exception(e)
      saveError(e)
    
    if muchTooOld:
      sgvStr = "---"
      sgvDiffStr = "(--)"
      arrowColor = M5.Display.COLOR.BLACK #hide arrow

    #draw current time
    printLocaltime(mode, secondsDiff, useLock=True)  
 
    #draw battery level 
    printBatteryLevel(useLock=True)
 
    # Top separator line (fixed header, 5px thick grey)
    if clear:
      drawSeparatorLine(TOP_PANEL_BOTTOM_Y)

    # Middle panel geometry strictly between the two 5px separators
    mid_top = TOP_PANEL_BOTTOM_Y + 4
    mid_bot = BOTTOM_PANEL_DEFAULT_Y - 4
    mid_h = mid_bot - mid_top

    # Left column (x = 20..856): maximum-size SGV value + mg/dL right beside it
    sgv_col_x = 20
    sgv_col_end = 856
    M5.Display.setFont(M5.Display.FONTS.DejaVu40)
    M5.Display.setTextSize(SGV_UNIT_SIZE)
    w_unit = M5.Display.textWidth(SGV_LABEL)
    fh_unit = M5.Display.fontHeight()
    sgv_fit_w = sgv_col_end - sgv_col_x - w_unit - 8
    M5.Display.setFont(M5.Display.FONTS.DejaVu72)
    M5.Display.setTextSize(SGV_TEXT_SIZE)
    w_sgv_raw = M5.Display.textWidth(sgvStr)
    sgv_sx = SGV_TEXT_SIZE
    if w_sgv_raw > sgv_fit_w and w_sgv_raw > 0:
       sgv_sx = SGV_TEXT_SIZE * (sgv_fit_w / w_sgv_raw)
    sgv_sy = min(SGV_TEXT_SIZE_Y, sgv_sx * 1.20)
    try:
       M5.Display.setTextSize(sgv_sx, sgv_sy)
    except Exception:
       M5.Display.setTextSize(sgv_sx)
    w_sgv = M5.Display.textWidth(sgvStr)
    f_sgv = M5.Display.fontHeight()
    sgv_x = sgv_col_x
    # Visually center SGV digits between top and bottom separators (+16px lower)
    sgv_y = mid_top + int((mid_h - f_sgv) / 2) - int(f_sgv * 0.02) + 16
    sgv_bottom_y = sgv_y + int(f_sgv * 0.82)

    drawSgv = False
    if ("sgvStr" in prevStr and prevStr["sgvStr"] != sgvStr) or ("sgvStrColor" in prevStr and prevStr["sgvStrColor"] != backgroundColor):
       M5.Display.fillRect(0, mid_top, sgv_col_end, mid_h, M5.Display.COLOR.BLACK)
       drawSgv = True
    if drawSgv or "sgvStr" not in prevStr:
       try:
          M5.Display.setClipRect(0, mid_top, SCREEN_WIDTH, mid_h)
       except Exception:
          pass
       printText(sgvStr, sgv_x, sgv_y, backgroundColor=None, textColor=backgroundColor)
       M5.Display.setFont(M5.Display.FONTS.DejaVu40)
       try:
          M5.Display.setTextSize(SGV_UNIT_SIZE, SGV_UNIT_SIZE)
       except Exception:
          M5.Display.setTextSize(SGV_UNIT_SIZE)
       unit_x = sgv_x + w_sgv + 8
       # Align visual baseline of mg/dL flush with the bottom of SGV digits
       unit_y = sgv_bottom_y - int(fh_unit * 0.82)
       printText(SGV_LABEL, unit_x, unit_y, font=M5.Display.FONTS.DejaVu40, backgroundColor=None, textColor=DARKGREY, silent=True)
       try:
          M5.Display.clearClipRect()
       except Exception:
          pass
       # Re-assert both 5px separators
       drawSeparatorLine(TOP_PANEL_BOTTOM_Y)
       drawSeparatorLine(BOTTOM_PANEL_DEFAULT_Y)
    try:
       M5.Display.setTextSize(1, 1)
    except Exception:
       M5.Display.setTextSize(1)

    prevStr["sgvStr"] = sgvStr
    prevStr["sgvStrColor"] = backgroundColor

    # Right column (x = 858..1260): Row 1 = Diff + Arrow, Row 2 = 5-seg Freshness
    right_margin = SCREEN_WIDTH - 20
    arrow_r = 46
    arrow_cx = right_margin - 46
    row1_cy = mid_top + 117
    row1_clear_h = 239

    # Compute SGV diff color first so color changes also trigger a clean redraw
    sgvDiffColor = DARKGREY
    if not tooOld and not muchTooOld:
      fabsSgvDiff = math.fabs(sgvDiff)
      if sgv <= EMERGENCY_MIN:
        sgvDiffColor = DARKGREEN if sgvDiff > 0 else RED
      elif sgv >= EMERGENCY_MAX:
        sgvDiffColor = DARKGREEN if sgvDiff < 0 else RED
      elif sgv < MIN:
        sgvDiffColor = DARKGREEN if sgvDiff > 0 else RED
      elif sgv > MAX:
        sgvDiffColor = DARKGREEN if sgvDiff < 0 else RED
      else:
        sgvDiffColor = ORANGE if fabsSgvDiff >= 30 else DARKGREY

    # Row 1a: SGV diff right-aligned next to arrow (fills width and extends vertically toward freshness bar)
    diff_clear_x = sgv_col_end + 2
    diff_right_limit = arrow_cx - 52
    diff_max_w = diff_right_limit - diff_clear_x
    M5.Display.setFont(M5.Display.FONTS.DejaVu72)
    M5.Display.setTextSize(DIFF_TEXT_SIZE)
    w_diff_raw = M5.Display.textWidth(sgvDiffStr)
    diff_sx = DIFF_TEXT_SIZE
    if w_diff_raw > diff_max_w and w_diff_raw > 0:
       diff_sx = DIFF_TEXT_SIZE * (diff_max_w / w_diff_raw)
    diff_sy = min(DIFF_TEXT_SIZE, diff_sx * 1.45)
    try:
       M5.Display.setTextSize(diff_sx, diff_sy)
    except Exception:
       M5.Display.setTextSize(diff_sx)
    w_diff = M5.Display.textWidth(sgvDiffStr)
    f_diff = M5.Display.fontHeight()
    diff_x = max(diff_clear_x, diff_right_limit - w_diff)
    diff_y = row1_cy - int(f_diff / 2) - int(f_diff * 0.015)

    drawSgvDiff = False
    if ("sgvDiffStr" in prevStr and prevStr["sgvDiffStr"] != sgvDiffStr) or ("sgvDiffColor" in prevStr and prevStr["sgvDiffColor"] != sgvDiffColor):
       M5.Display.fillRect(diff_clear_x, mid_top, diff_right_limit - diff_clear_x + 2, row1_clear_h, M5.Display.COLOR.BLACK)
       drawSgvDiff = True
    if drawSgvDiff or "sgvDiffStr" not in prevStr:
       try:
          M5.Display.setClipRect(0, mid_top, SCREEN_WIDTH, row1_clear_h)
       except Exception:
          pass
       printText(sgvDiffStr, diff_x, diff_y, backgroundColor=None, textColor=sgvDiffColor)
       try:
          M5.Display.clearClipRect()
       except Exception:
          pass
       drawSeparatorLine(TOP_PANEL_BOTTOM_Y)
    try:
       M5.Display.setTextSize(1, 1)
    except Exception:
       M5.Display.setTextSize(1)
    prevStr["sgvDiffStr"] = sgvDiffStr
    prevStr["sgvDiffColor"] = sgvDiffColor

    # Row 1b: Trend arrow (clear generous square box before redraw)
    if "directionStr" not in prevStr or prevStr["directionStr"] != directionStr or "directionStrColor" not in prevStr or prevStr["directionStrColor"] != arrowColor:
       M5.Display.fillRect(arrow_cx - 54, mid_top, SCREEN_WIDTH - (arrow_cx - 54), row1_clear_h, M5.Display.COLOR.BLACK)
       if directionStr == 'DoubleUp': drawArrow(arrow_cx, row1_cy, radius=arrow_r, color=arrowColor, is_double=True)
       elif directionStr == 'DoubleDown': drawArrow(arrow_cx, row1_cy, radius=arrow_r, angle_degrees=180, color=arrowColor, is_double=True)
       elif directionStr == 'SingleUp': drawArrow(arrow_cx, row1_cy, radius=arrow_r, color=arrowColor)
       elif directionStr == 'SingleDown': drawArrow(arrow_cx, row1_cy, radius=arrow_r, angle_degrees=180, color=arrowColor)
       elif directionStr == 'Flat': drawArrow(arrow_cx, row1_cy, radius=arrow_r, angle_degrees=90, color=arrowColor)
       elif directionStr == 'FortyFiveUp': drawArrow(arrow_cx, row1_cy, radius=arrow_r, angle_degrees=45, color=arrowColor)
       elif directionStr == 'FortyFiveDown': drawArrow(arrow_cx, row1_cy, radius=arrow_r, angle_degrees=135, color=arrowColor)
    prevStr["directionStr"] = directionStr
    prevStr["directionStrColor"] = arrowColor

    # Row 2: 5-segment freshness indicator (cleanly right-aligned under diff + arrow)
    try:
       the_date = getDateTuple(sgvDateStr)
       diff_sec = max(0, now - utime.mktime(the_date))
       minutes_ago = int(diff_sec // 60)
    except Exception:
       minutes_ago = 0

    if minutes_ago < 5:
       lineState = f"norm_{minutes_ago}"
    elif minutes_ago < 10:
       lineState = f"overdue_{minutes_ago}"
    elif minutes_ago < MUCH_TOO_OLD_DATA:
       red_blocks = min(5, minutes_ago // 10)
       lineState = f"stale_{red_blocks}"
    else:
       lineState = "dead_0"

    seg_total_w = 394
    seg_x0 = right_margin - seg_total_w
    seg_h = 34
    # Align bottom of freshness bar flush with the bottom baseline of SGV and mg/dL
    seg_y = max(mid_top + row1_clear_h + 10, min(mid_bot - seg_h - 8, sgv_bottom_y - seg_h))

    drawDateLines = False
    if "dateStr" in prevStr and prevStr["dateStr"] != lineState:
       M5.Display.fillRect(seg_x0 - 8, seg_y - 8, seg_total_w + 16, seg_h + 16, M5.Display.COLOR.BLACK)
       drawDateLines = True

    if drawDateLines or "dateStr" not in prevStr:
       gap = 14
       seg_w = int((seg_total_w - 4 * gap) / 5)

       if minutes_ago < 5:
          for i in range(5):
             seg_x = seg_x0 + i * (seg_w + gap)
             if i < minutes_ago:
                M5.Display.fillRect(seg_x, seg_y, seg_w, seg_h, DARKGREY)
             else:
                M5.Display.drawRect(seg_x, seg_y, seg_w, seg_h, DARKGREY)
                M5.Display.drawRect(seg_x + 1, seg_y + 1, seg_w - 2, seg_h - 2, DARKGREY)
       elif minutes_ago < 10:
          overdue_mins = minutes_ago - 5
          for i in range(5):
             seg_x = seg_x0 + i * (seg_w + gap)
             if i < overdue_mins:
                M5.Display.fillRect(seg_x, seg_y, seg_w, seg_h, ORANGE)
             else:
                M5.Display.fillRect(seg_x, seg_y, seg_w, seg_h, DARKGREY)
       elif minutes_ago < MUCH_TOO_OLD_DATA:
          red_blocks = min(5, minutes_ago // 10)
          for i in range(5):
             seg_x = seg_x0 + i * (seg_w + gap)
             if i < red_blocks:
                M5.Display.fillRect(seg_x, seg_y, seg_w, seg_h, RED)
             else:
                M5.Display.drawRect(seg_x, seg_y, seg_w, seg_h, RED)
                M5.Display.drawRect(seg_x + 1, seg_y + 1, seg_w - 2, seg_h - 2, RED)
       else:
          for i in range(5):
             seg_x = seg_x0 + i * (seg_w + gap)
             M5.Display.drawRect(seg_x, seg_y, seg_w, seg_h, RED)
             M5.Display.drawRect(seg_x + 1, seg_y + 1, seg_w - 2, seg_h - 2, RED)

    prevStr["dateStr"] = lineState

    # Bottom panel (weather / 1d / 7d / 30d / 90d stats)
    bottomPanelY = BOTTOM_PANEL_DEFAULT_Y
    lastNoNetwork = noNetwork
    drawBottomPanel(useLock=True, noNetwork=noNetwork, forceClear=clear, refreshEnv=True)

    if firstRun: firstRun = False
    print("Printing screen finished in " + str((utime.time() - s)) + " secs ...")
   finally:
    try:
      M5.Display.clearClipRect()
    except Exception:
      pass
    try:
      M5.Display.setTextSize(1, 1)
    except Exception:
      M5.Display.setTextSize(1)
    drawScreenLock.release()
  else:    
    print("Printing locked!")

# ------

def resetWifi():
  try:
    print("Resetting WiFi interface...")
    nic = network.WLAN(network.STA_IF)
    try:
      nic.disconnect()
    except Exception:
      pass
    try:
      nic.active(False)
    except Exception:
      pass
    time.sleep(1)
    nic.active(True)
    time.sleep(0.5)
  except Exception as e:
    sys.print_exception(e)
    saveError(e, "resetWifi")

def _recordTransportFailure(context, err=None):
  global consecutiveTransportFailures, shuttingDown
  consecutiveTransportFailures += 1
  if err is not None:
    sys.print_exception(err)
  if consecutiveTransportFailures == 1 or (consecutiveTransportFailures % WIFI_RESET_FAILURE_THRESHOLD) == 0:
    saveError(err if err is not None else context, f"{context} fail#{consecutiveTransportFailures}")
  if consecutiveTransportFailures >= REBOOT_FAILURE_THRESHOLD:
    print(f"Too many transport failures ({consecutiveTransportFailures}). Rebooting...")
    saveError(f"Rebooting after {consecutiveTransportFailures} transport failures", context)
    shuttingDown = True
    time.sleep(0.5)
    machine.reset()
  elif consecutiveTransportFailures == WIFI_RESET_FAILURE_THRESHOLD:
    resetWifi()

def _connectCredentials(nic, ssid, password, printText=False):
  if not ssid:
    return False
  try:
    if printText:
      printCenteredText("Connecting wifi...", mode, backgroundColor=M5.Display.COLOR.BLACK, textColor=DARKGREY)
    print('Connecting wifi ' + ssid)
    try:
      nic.disconnect()
    except Exception:
      pass
    if password:
      nic.connect(ssid, password)
    else:
      nic.connect(ssid)
    for _ in range(40):
      _feedWdt()
      if nic.isconnected():
        print("WiFi connected.")
        return True
      time.sleep(0.25)
  except Exception as e:
    sys.print_exception(e)
  return False

def connectToWifi(printText = True):
  global wifi_ssid, wifi_password, config, mode
  nic = network.WLAN(network.STA_IF)
  nic.active(True)
  
  if nic.isconnected():
    return True

  if printText == True:
    printCenteredText("Scanning wifi...", mode, backgroundColor=M5.Display.COLOR.BLACK, textColor=DARKGREY)
  
  wifi_entries = config.get("wifi", []) if isinstance(config, dict) else []
  matched_ssid = None
  matched_password = None
  
  retry = 0
  scan_attempts = 6 if printText else 2
  while matched_ssid is None and retry < scan_attempts:
    _feedWdt()
    try: 
      nets = nic.scan()
      for result in nets:
        is_hidden = result[5] if len(result) > 5 else 0
        if is_hidden == 0:
          temp_ssid = result[0].decode()
          for wifi_entry in wifi_entries:
            if wifi_entry.get("ssid") == temp_ssid:
              matched_ssid = temp_ssid
              matched_password = wifi_entry.get("password", "")
              break
        if matched_ssid is not None: break
    except Exception as e:
      sys.print_exception(e)
      saveError(e, "wifi_scan")
    
    if matched_ssid is None:
      retry += 1
      time.sleep(1)

  if matched_ssid is not None:
    if _connectCredentials(nic, matched_ssid, matched_password, printText=printText):
      wifi_ssid = matched_ssid
      wifi_password = matched_password
      return True

  # Direct connect fallback (supports hidden SSIDs, open networks, and empty scan after WiFi reset)
  candidates = []
  if 'wifi_ssid' in globals() and wifi_ssid:
    candidates.append((wifi_ssid, wifi_password if 'wifi_password' in globals() else ""))
  for wifi_entry in wifi_entries:
    s_name = wifi_entry.get("ssid")
    if s_name and all(c[0] != s_name for c in candidates):
      candidates.append((s_name, wifi_entry.get("password", "")))

  for cand_ssid, cand_pw in candidates:
    if _connectCredentials(nic, cand_ssid, cand_pw, printText=printText):
      wifi_ssid = cand_ssid
      wifi_password = cand_pw
      return True

  return False

def fetchStatsInterval(interval, local_day):
  global API_ENDPOINT, API_TOKEN, LOCALE, TIMEZONE, statsCache, lastStatsFetch, lastStatsDay, consecutiveTransportFailures
  resp = None
  try:
    gc.collect()
    url = f"{API_ENDPOINT}/stats.json?action=stats&interval={interval}&cgmMetrics=true"
    print(f"Fetching {interval}d diabetes stats...")
    resp = requests2.get(
      url,
      headers={"api-secret": API_TOKEN, "accept-language": LOCALE, "accept-charset": "ascii", "x-gms-tz": TIMEZONE},
      timeout=REQUEST_TIMEOUT_SEC
    )
    if resp.status_code == 200:
      data = resp.json()
      resp.close()
      resp = None
      gc.collect()
      if isinstance(data, dict) and "error" not in data:
        statsCache[interval] = data
        lastStatsFetch[interval] = utime.time()
        lastStatsDay[interval] = local_day
        consecutiveTransportFailures = 0
        saveStatsFile(statsFilename(interval), data)
        return True
      else:
        print(f"Stats ({interval}d) error payload: {data}")
    else:
      print(f"Stats ({interval}d) status code: {resp.status_code}")
      _recordTransportFailure(f"stats_{interval}d_http_{resp.status_code}")
  except Exception as e:
    _recordTransportFailure(f"stats_{interval}d", e)
  finally:
    if resp != None:
      try: resp.close()
      except: pass
    resp = None
    gc.collect()
  return False

def serviceDeferredUi():
  global modeChangeDirty, bottomPanelDirty, envRefreshDirty, configSaveDirty, swipeRestartDirty, response, lastNoNetwork, config, mode, firstRun
  if swipeRestartDirty:
    swipeRestartDirty = False
    ap.saveConfigFile(config)
    printCenteredText("Restarting...", mode, backgroundColor=RED, clear=True)
    time.sleep(1)
    machine.reset()
    return True
  if configSaveDirty:
    configSaveDirty = False
    ap.saveConfigFile(config)
  if modeChangeDirty:
    modeChangeDirty = False
    if response != None and len(response) > 0:
      drawScreen(response[0], noNetwork=lastNoNetwork, clear=True)
  if bottomPanelDirty and not firstRun:
    drawBottomPanel(useLock=False, noNetwork=lastNoNetwork, forceClear=True)
  if envRefreshDirty and not firstRun:
    envRefreshDirty = False
    if getBottomMode() == "weather":
      drawBottomPanel(useLock=False, noNetwork=lastNoNetwork, forceClear=False, refreshEnv=True)
  return False

def sleepWithLocalRefresh(total_sec):
  # Sleep without network calls; service deferred UI flags and redraw freshness bar locally every minute
  global wakeBackend, lastBackendHeartbeat, response, lastNoNetwork, modeChangeDirty, bottomPanelDirty, configSaveDirty, swipeRestartDirty
  end = utime.time() + total_sec
  next_refresh = utime.time() + LOCAL_REFRESH_INTERVAL_SEC
  while True:
    now_ts = utime.time()
    lastBackendHeartbeat = now_ts
    if serviceDeferredUi():
      return
    if wakeBackend:
      wakeBackend = False
      return
    if now_ts >= end:
      return
    if now_ts >= next_refresh:
      next_refresh = now_ts + LOCAL_REFRESH_INTERVAL_SEC
      try:
        if response != None and len(response) > 0:
          drawScreen(response[0], noNetwork=lastNoNetwork, clear=False)
      except Exception as e:
        sys.print_exception(e)
        saveError(e, "local_refresh")
    time.sleep(0.2)

def invalidateAllStatsCache():
  global lastStatsFetch
  for iv in STATS_INTERVALS:
    lastStatsFetch[iv] = 0

def backendMonitor():
  global response, API_ENDPOINT, API_TOKEN, LOCALE, TIMEZONE, startTime, sgvDict, secondsDiff, backendResponse, mode, wifi_ssid, wifi_password, statsCache, lastStatsFetch, lastStatsDay, lastNtpSync, lastBackendHeartbeat, consecutiveTransportFailures
  lastid = -1
  last_entry_time = -1
  last_window_sig = None
  retry_count = 0
  
  while True:
    backendResponse = None
    lastBackendHeartbeat = utime.time()
    serviceDeferredUi()
    try:
      # Check and reconnect WiFi if needed
      if not network.WLAN(network.STA_IF).isconnected():
        print("WiFi connection lost. Attempting to reconnect...")
        if not connectToWifi(printText = False):
            _recordTransportFailure("wifi_reconnect")
            print("Reconnection failed. Retrying in 10s...")
            sleepWithLocalRefresh(10)
            continue

      printTime((utime.time() - startTime), prefix="Uptime is")
      s = utime.time()

      # Daily NTP re-sync (or lazy retry if startup fell back to existing RTC)
      if lastNtpSync == 0 or (s - lastNtpSync) >= NTP_RESYNC_INTERVAL_SEC:
        if syncNtpTime(max_attempts=3) is not None:
          lastNtpSync = utime.time()

      # Calculate time relative to the last known SGV reading
      now_datetime = getRtcDatetime()
      now = utime.mktime((now_datetime[0], now_datetime[1], now_datetime[2], now_datetime[3], now_datetime[4], now_datetime[5], 0, 0)) + secondsDiff
      local_day = utime.localtime(now)[:3]
      prev_diff = max(0, now - last_entry_time) if last_entry_time > 0 else 0
      time_until_target = EXPECTED_INTERVAL_SEC - prev_diff

      # Bounded arrival window: long-poll only near expected 5-min arrival (295s..390s).
      # Beyond 390s overdue (1h warmup / multi-hour sensor outage), drop waitfornextid and poll once/min.
      in_arrival_window = (
        lastid != -1
        and time_until_target <= LEAD_TIME_SEC
        and prev_diff <= (EXPECTED_INTERVAL_SEC + ARRIVAL_WINDOW_OVERDUE_MAX_SEC)
      )
      in_maintenance_mode = (
        lastid != -1
        and prev_diff > (EXPECTED_INTERVAL_SEC + ARRIVAL_WINDOW_OVERDUE_MAX_SEC)
      )

      active_interval = getBottomInterval() or 1
      active_stats = statsCache.get(active_interval)
      active_day_changed = (lastStatsDay.get(active_interval) is not None and local_day != lastStatsDay.get(active_interval))
      active_stale = (utime.time() - lastStatsFetch.get(active_interval, 0)) >= STATS_REFRESH_INTERVALS.get(active_interval, 3600)
      need_all = (lastid == -1 or in_arrival_window or active_day_changed or active_stats is None or active_stale)

      if in_arrival_window:
        current_timeout_sec = TARGET_TIMEOUT_SEC if retry_count == 0 else 15
        backend_url = f"{API_ENDPOINT}/entries.json?action=all&count=10&interval={active_interval}&cgmMetrics=true&waitfornextid={lastid}&timeout={current_timeout_sec * 1000}"
        backendResponseTimeout = current_timeout_sec + 5
        print(f"Calling backend (arrival window + {active_interval}d stats, waitfornextid={lastid}, timeout={current_timeout_sec}s)...")
      elif need_all:
        backend_url = f"{API_ENDPOINT}/entries.json?action=all&count=10&interval={active_interval}&cgmMetrics=true"
        backendResponseTimeout = REQUEST_TIMEOUT_SEC
        print(f"Calling backend (entries + {active_interval}d stats, maint={in_maintenance_mode}, retry={retry_count})...")
      else:
        backend_url = f"{API_ENDPOINT}/entries.json?count=10"
        backendResponseTimeout = REQUEST_TIMEOUT_SEC
        print(f"Calling backend (maintenance/offline poll, diff={prev_diff}s, retry={retry_count})...")

      gc.collect()
      backendResponse = requests2.get(
        backend_url, 
        headers={"api-secret": API_TOKEN, "accept-language": LOCALE, "accept-charset": "ascii", "x-gms-tz": TIMEZONE},
        timeout=backendResponseTimeout
      )
      
      print("Response status code:", backendResponse.status_code)
      if backendResponse.status_code == 200:
        raw_response = backendResponse.json()
        backendResponse.close()
        backendResponse = None
        gc.collect()
        printTime((utime.time() - s), prefix="Received in")

        stats_bundled = False
        if isinstance(raw_response, dict) and "entries" in raw_response:
          entries_list = raw_response.get("entries")
          new_stats = raw_response.get("stats")
          if isinstance(new_stats, dict) and "error" not in new_stats:
            statsCache[active_interval] = new_stats
            lastStatsFetch[active_interval] = utime.time()
            lastStatsDay[active_interval] = local_day
            saveStatsFile(statsFilename(active_interval), new_stats)
            stats_bundled = True
        else:
          entries_list = raw_response
        
        if isinstance(entries_list, list) and len(entries_list) > 0:
          retry_count = 0
          consecutiveTransportFailures = 0
          entries_list = sortEntriesDescending(entries_list)
          response = entries_list
          new_id = response[0]["id"]
          is_new_entry = (new_id != lastid)
          window_sig = tuple((e.get("id"), e.get("sgv"), e.get("date")) for e in response)
          is_window_changed = (last_window_sig is not None and window_sig != last_window_sig)
          is_backfill_only = (is_window_changed and not is_new_entry)
          is_outage_recovery = (is_new_entry and lastid != -1 and prev_diff > BACKFILL_RECOVERY_GAP_SEC)
          last_window_sig = window_sig
          
          the_date = getDateTuple(response[0]["date"])
          last_entry_time = utime.mktime(the_date)
          
          if is_new_entry or is_window_changed:
            lastid = new_id
            sgv = response[0]["sgv"]
            sgvDate = response[0]["date"]
            print("Sgv:", sgv, "(backfill)" if is_backfill_only else "")
            print("Direction:", response[0]["direction"])
            print("Read: " + sgvDate + " (" + TIMEZONE + ")")
            sgvDiff = 0
            if len(response) > 1: sgvDiff = sgv - response[1]["sgv"]
            print("Sgv diff from previous read:", sgvDiff)
            try:
              persistEntries()
            except Exception as pe:
              sys.print_exception(pe)
              saveError(pe, "persistEntries")

          # Invalidate all stats intervals when historical backfill arrives or recovering from outage
          if is_backfill_only or is_outage_recovery:
            print("Backfill/outage recovery detected; invalidating stats cache...")
            invalidateAllStatsCache()
            if stats_bundled:
              lastStatsFetch[active_interval] = utime.time()

          drawScreen(response[0], clear=False)
          lastBackendHeartbeat = utime.time()

          # Lazily refresh at most ONE stale/missing stats interval per cycle (after short cooldown + GC)
          now_ts = utime.time()
          stats_order = (active_interval,) + tuple(iv for iv in STATS_INTERVALS if iv != active_interval)
          for iv in stats_order:
            if iv == active_interval and stats_bundled and lastStatsFetch.get(iv, 0) > 0:
              continue
            iv_day_changed = (lastStatsDay.get(iv) is not None and local_day != lastStatsDay.get(iv))
            iv_stale = (now_ts - lastStatsFetch.get(iv, 0)) >= STATS_REFRESH_INTERVALS.get(iv, 3600)
            if statsCache.get(iv) is None or iv_day_changed or iv_stale:
              time.sleep(STATS_COOLDOWN_SEC)
              if fetchStatsInterval(iv, local_day):
                if getBottomMode() == f"{iv}d":
                  drawBottomPanel(useLock=False, noNetwork=False)
              break
          
          # Compute next sleep duration based on time until next 5-minute SGV reading
          now_datetime = getRtcDatetime()
          now = utime.mktime((now_datetime[0], now_datetime[1], now_datetime[2], now_datetime[3], now_datetime[4], now_datetime[5], 0, 0)) + secondsDiff
          diff = max(0, now - last_entry_time)
          time_until_target = EXPECTED_INTERVAL_SEC - diff
          
          if diff > (EXPECTED_INTERVAL_SEC + ARRIVAL_WINDOW_OVERDUE_MAX_SEC):
            # Maintenance / multi-hour sensor outage: lightweight 60s polling
            sleep_time = POLL_INTERVAL_SEC
          elif is_new_entry:
            sleep_time = max(5, time_until_target - LEAD_TIME_SEC)
          elif time_until_target <= 0:
            # Inside bounded 90s arrival window: short retry pause
            sleep_time = 10
          else:
            # Sleep (no network) until just before the next expected reading
            sleep_time = max(5, time_until_target - LEAD_TIME_SEC)
          sleep_time = min(sleep_time, EXPECTED_INTERVAL_SEC)
            
          print(f"Next backend call in {sleep_time}s (next SGV in ~{time_until_target}s)...")
          lastBackendHeartbeat = utime.time()
          sleepWithLocalRefresh(sleep_time)
        else:
          print("Warning: backend returned HTTP 200 with empty/unexpected entries payload")
          _recordTransportFailure("empty_entries_payload")
          lastBackendHeartbeat = utime.time()
          sleepWithLocalRefresh(POLL_INTERVAL_SEC)
      else:
        raise ValueError("Backend response error code " + str(backendResponse.status_code))   
        
    except Exception as e:
      retry_count += 1
      _recordTransportFailure("backendMonitor", e)
      
      if response == None: readResponseFile()
      try: 
        if response != None and len(response) >= 1: 
          drawScreen(response[0], noNetwork=True, clear=False)
        else:
          printCenteredText("Network error! Please wait.", mode, backgroundColor=RED, clear=True)
      except Exception as de:
        sys.print_exception(de)
        saveError(de, "error_draw")
      
      # Exponential backoff: 5, 10, 20, 40, 60, 60...
      wait_time = min(60, 5 * (2**(retry_count-1)))
      print(f"Backend call error (fail#{consecutiveTransportFailures}). Retry in {wait_time} secs ...")
      lastBackendHeartbeat = utime.time()
      sleepWithLocalRefresh(wait_time)
    finally:
      if backendResponse != None:
        try: backendResponse.close()
        except: pass
        backendResponse = None
      gc.collect()
    print("---------------------------")

def setEmergencyrgbUnitColor(setBeepColorIndex, beepColor):
  global rgbUnit
  setBlackColorIndex = setBeepColorIndex-1
  if setBlackColorIndex == -1: setBlackColorIndex = 2
  #print('Colors: ' + str(setBlackColorIndex) + ' ' + str(setBeepColorIndex))
  if rgbUnit != None:
    rgbUnit.set_color(setBlackColorIndex, M5.Display.COLOR.BLACK)
    rgbUnit.set_color(setBeepColorIndex, beepColor)
        
def playAlarmPattern(alarm_type, repeat_count=0):
  global emergency
  if alarm_type == "low":
    # Urgent triple high-pitched beep, ramping gently 56 -> 76 -> 96 -> 112 (capped at MAX_BEEPER_VOLUME)
    vol = min(MAX_BEEPER_VOLUME, 56 + repeat_count * 20)
    M5.Speaker.setVolume(vol)
    for i in range(3):
      if not emergency:
        break
      M5.Speaker.tone(1100, 180)
      if i < 2:
        time.sleep(0.30)
  elif alarm_type == "high":
    # Gentle double medium-pitched chime
    M5.Speaker.setVolume(min(MAX_BEEPER_VOLUME, 88))
    for i in range(2):
      if not emergency:
        break
      M5.Speaker.tone(850, 250)
      if i < 1:
        time.sleep(0.40)
  else:
    # Single short low blip for low battery or stale data
    M5.Speaker.setVolume(min(MAX_BEEPER_VOLUME, 72))
    M5.Speaker.tone(500, 180)

def emergencyMonitor():
  global emergency, emergencyType, response, rgbUnit, beeperExecuted, EMERGENCY_MAX, EMERGENCY_MIN, OLD_DATA_EMERGENCY
  set_colorIndex = 0
  last_alarm_type = None
  last_beep_time = 0
  low_repeat_count = 0
  led_was_on = False
  
  while True:
   try:
    if emergency:
      batteryLevel = getBatteryLevel()
      sgv = response[0]['sgv'] if (response and len(response) > 0 and isinstance(response[0], dict) and 'sgv' in response[0]) else None
      cur_type = emergencyType
      if cur_type is None:
        if sgv is not None and sgv <= EMERGENCY_MIN: cur_type = "low"
        elif sgv is not None and sgv > EMERGENCY_MAX: cur_type = "high"
        elif batteryLevel < 10: cur_type = "battery"
        else: cur_type = "stale"

      if cur_type == "battery":
        print('Low battery level ' + str(batteryLevel) + "%!!!")
      elif cur_type in ("low", "high") and sgv is not None:
        print('Emergency glucose level ' + str(sgv) + ' (' + cur_type + ')!!!')
      else:
        print('SGV data is older than ' + str(OLD_DATA_EMERGENCY) + ' minutes!!!')  
      
      if rgbUnit != None:
        beepColor = ORANGE if cur_type == "high" else RED
        setEmergencyrgbUnitColor(set_colorIndex, beepColor)
        set_colorIndex = (set_colorIndex + 1) % 3

      # Reset single-shot latch if emergency escalated to a different type (e.g. battery/high -> low)
      if cur_type != last_alarm_type:
        beeperExecuted = False
        low_repeat_count = 0
        last_beep_time = 0
        last_alarm_type = cur_type

      now_ts = utime.time()
      should_beep = False
      if cur_type == "low":
        if (not beeperExecuted) or ((now_ts - last_beep_time) >= LOW_BEEPER_REPEAT_SEC):
          should_beep = checkBeeper()
      elif not beeperExecuted:
        should_beep = checkBeeper()

      M5.Power.setLed(255)
      led_was_on = True
      if should_beep:
        playAlarmPattern(cur_type, repeat_count=low_repeat_count)
        beeperExecuted = True
        last_beep_time = utime.time()
        if cur_type == "low":
          low_repeat_count += 1
        M5.Power.setLed(0)
        led_was_on = False
        time.sleep(0.5)
      else:
        time.sleep(0.5)
        M5.Power.setLed(0)
        led_was_on = False
        time.sleep(0.5)
    else:
      if led_was_on:
        M5.Power.setLed(0)
        led_was_on = False
      beeperExecuted = False
      last_alarm_type = None
      last_beep_time = 0
      low_repeat_count = 0
      set_colorIndex = 0
      time.sleep(1)
   except Exception as e:
    sys.print_exception(e)
    saveError(e)
    time.sleep(1)

def accelCallback(t):
  global mode, config, modeChangeDirty, configSaveDirty
  try:
    acceleration = M5.Imu.getAccel()
    if acceleration[0] > 1.0 and mode == 0:
      mode = 4 #flip
      config["screen-mode"] = mode
      modeChangeDirty = True
      configSaveDirty = True
    elif acceleration[0] < -1.0 and mode == 4:
      mode = 0 #normal
      config["screen-mode"] = mode
      modeChangeDirty = True
      configSaveDirty = True
  except Exception:
    pass

# --- State Variables ---
was_pressed = False
start_x = 0
start_y = 0
last_x = 0
last_y = 0
hold_frames = 0
did_hold_ramp = False
did_ap_hold = False
touch_handled_emergency = False

def _isClockTouch(x, y):
    return x < SCREEN_WIDTH - 170 and y < TOP_PANEL_BOTTOM_Y

def _isBatteryTouch(x, y):
    return x >= SCREEN_WIDTH - 170 and y < TOP_PANEL_BOTTOM_Y

def _isMiddleTouch(y):
    return TOP_PANEL_BOTTOM_Y <= y < bottomPanelY

# Touch & Gesture Map (polled every 100ms by touchPadTimer):
# - During alarm (emergency): any touch (even dragged/swiped) silences & snoozes 30 min.
# - In AP config mode (inApMode): tap anywhere saves config=1 and restarts in normal mode.
# - Clock (x < 1110, y < 204): tap toggles HH:MM <-> HH:MM:SS immediately.
# - Battery (x >= 1110, y < 204): steady 3s hold enters AP config mode (short tap ignored).
# - Middle panel (204 <= y < 552): tap cycles brightness; hold ramps smoothly and saves.
# - Bottom panel (y >= 552): tap cycles weather -> 1d -> 7d -> 30d -> 90d.
# - Normal-mode swipes (> MIN_SWIPE_DIST): ignored to prevent accidental AP reboots.
def touchPadCallback(t):
    global was_pressed, start_x, start_y, last_x, last_y, hold_frames, did_hold_ramp, did_ap_hold, SHOW_SECONDS, touch_handled_emergency, emergency, bottomPanelY, lastNoNetwork, firstRun, config, bottomPanelDirty, configSaveDirty, inApMode, shuttingDown
    
    if shuttingDown:
        return

    M5.update()
    
    # check how many fingers are touching
    count = M5.Touch.getCount()
    
    # === STATE 1: TOUCHING ===
    if count > 0:
        curr_x = M5.Touch.getX()
        curr_y = M5.Touch.getY()
        
        # If this is the FIRST frame of the touch
        if not was_pressed:
            was_pressed = True
            start_x = curr_x
            start_y = curr_y
            hold_frames = 0
            did_hold_ramp = False
            did_ap_hold = False
            touch_handled_emergency = emergency
            print("Touch Start:", start_x, start_y)
            if emergency:
                onTouchTap()
        else:
            hold_frames += 1
            if not inApMode and not touch_handled_emergency:
                steady = abs(curr_x - start_x) < 40 and abs(curr_y - start_y) < 40
                # 3-second steady hold on battery area (top-right) enters AP config mode
                if _isBatteryTouch(start_x, start_y) and steady:
                    if not did_ap_hold and hold_frames >= AP_HOLD_FRAMES:
                        did_ap_hold = True
                        print("--- HOLD 3s (Battery -> AP Config) ---")
                        onTouchSwipe(t)
                # Smooth brightness ramp on steady hold in middle panel only
                elif _isMiddleTouch(start_y) and hold_frames >= 4 and steady:
                    onTouchTap(smooth=True)
                    did_hold_ramp = True
            
        # Continuously update the "last known" position while dragging
        last_x = curr_x
        last_y = curr_y

    # === STATE 2: RELEASED (Gesture End) ===
    elif count == 0 and was_pressed:
        was_pressed = False
        print("Touch Release at:", last_x, last_y)
        
        # Never allow a drag/swipe while silencing an alarm to trigger other actions
        if touch_handled_emergency:
            touch_handled_emergency = False
            print("--- TAP (Emergency Silenced) ---")
            return

        if did_ap_hold:
            did_ap_hold = False
            return

        # Calculate distance moved
        dx = last_x - start_x
        dy = last_y - start_y

        # In AP config mode, a tap anywhere restarts back into normal mode
        if inApMode:
            if abs(dx) <= MIN_SWIPE_DIST and abs(dy) <= MIN_SWIPE_DIST:
                if config != None:
                    print("--- TAP (AP Mode -> Normal Mode) ---")
                    onTouchSwipe(t)
            return

        # Ignore swipes in normal mode so wiping/dragging never causes accidental actions
        if abs(dx) > MIN_SWIPE_DIST or abs(dy) > MIN_SWIPE_DIST:
            return

        if _isClockTouch(start_x, start_y) and _isClockTouch(last_x, last_y):
            SHOW_SECONDS = not SHOW_SECONDS
            print("--- TAP (Show Seconds " + str(SHOW_SECONDS) + ") ---")
            if not firstRun:
                printLocaltime(mode, secondsDiff, silent=True, firstRun=firstRun)
        elif _isBatteryTouch(start_x, start_y) and _isBatteryTouch(last_x, last_y):
            print("--- TAP (Battery - hold 3s for AP) ---")
        elif start_y >= bottomPanelY and last_y >= bottomPanelY:
            new_bottom = cycleBottomMode()
            print("--- TAP (Bottom Panel -> " + new_bottom + ") ---")
            if not firstRun:
                drawBottomPanel(useLock=False, noNetwork=lastNoNetwork, forceClear=True)
        elif did_hold_ramp:
            did_hold_ramp = False
            configSaveDirty = True
            print("--- HOLD RELEASE (Brightness Saved) ---")
        elif _isMiddleTouch(start_y) and _isMiddleTouch(last_y):
            print("--- TAP (Middle Panel -> Brightness) ---")
            onTouchTap(saveConfig=True)


def localtimeCallback(t):
  global shuttingDown, mode, secondsDiff, firstRun, bottomPanelDirty, lastNoNetwork, lastBackendHeartbeat, hw_wdt
  if not shuttingDown:
    stalled = (lastBackendHeartbeat > 0 and (utime.time() - lastBackendHeartbeat) > BACKEND_STALL_TIMEOUT_SEC)
    if stalled:
      print("Backend stalled for >" + str(BACKEND_STALL_TIMEOUT_SEC) + "s! Rebooting...")
      shuttingDown = True
      machine.reset()
      return
    if hw_wdt is not None:
      try:
        hw_wdt.feed()
      except Exception:
        pass
    printLocaltime(mode, secondsDiff, silent=True, firstRun=firstRun)
    printBatteryLevel(useLock=False, silent=True)
    if bottomPanelDirty and not firstRun:
      drawBottomPanel(useLock=False, noNetwork=lastNoNetwork, forceClear=True)

def onTouchTap(saveConfig=False, smooth=False):
  global emergency, emergencyType, emergencyPause, configSaveDirty
  if emergency:
    emergency = False
    emergencyType = None
    emergencyPause = utime.time() + EMERGENCY_PAUSE_INTERVAL
  else:   
    global brightness, config
    if smooth:
      brightness += 8
      if brightness > 255: brightness = 1
    else:
      next_level = BRIGHTNESS_LEVELS[0]
      for lvl in BRIGHTNESS_LEVELS:
        if lvl > brightness:
          next_level = lvl
          break
      brightness = next_level
    M5.Widgets.setBrightness(brightness)
    config["brightness"] = brightness
    print("Setting brightness " + str(brightness))
    if saveConfig:
      configSaveDirty = True

def onTouchSwipe(t):
  global shuttingDown, mode, config, swipeRestartDirty, wakeBackend, lastBackendHeartbeat
  config[ap.CONFIG] = 1 if config[ap.CONFIG] == 0 else 0
  shuttingDown = True
  if lastBackendHeartbeat > 0:
    swipeRestartDirty = True
    wakeBackend = True
  else:
    ap.saveConfigFile(config)
    printCenteredText("Restarting...", mode, backgroundColor=RED, clear=True)
    time.sleep(1)
    machine.reset()

# main app code -------------------------------------------------------------------     

config = ap.readConfigFile()

M5.begin()

# UiFlow2 v2.5+ defaults TZ to GMT+8 (POSIX UTC-8); reset to UTC so localtime/mktime match NTP UTC
try:
   time.timezone("GMT0")
except Exception:
   pass

# UiFlow2 v2.5+ aliases DejaVu72 to Montserrat48 (48px instead of 72px); compute exact dynamic scales
try:
   M5.Display.setFont(M5.Display.FONTS.DejaVu40)
   M5.Display.setTextSize(SGV_UNIT_SIZE)
   _unit_w = M5.Display.textWidth(SGV_LABEL)
   M5.Display.setFont(M5.Display.FONTS.DejaVu72)
   M5.Display.setTextSize(1)
   _base72_h = M5.Display.fontHeight()
   _base72_w3 = max(M5.Display.textWidth("888"), M5.Display.textWidth("000"), M5.Display.textWidth("388"))
   _base72_wdiff = M5.Display.textWidth("(-99)")
   _base72_wclk5 = M5.Display.textWidth("00:00")
   _base72_wclk8 = M5.Display.textWidth("00:00:00")
   if _base72_h > 0:
      FONT72_SCALE = 72.0 / _base72_h
      _mid_h = (BOTTOM_PANEL_DEFAULT_Y - 4) - (TOP_PANEL_BOTTOM_Y + 4)
      _sgv_max_w = max(560, 836 - _unit_w - 10)
      CLOCK_TEXT_SIZE = min((TOP_PANEL_BOTTOM_Y - 16) / _base72_h, 940.0 / _base72_wclk5 if _base72_wclk5 > 0 else 2.4 * FONT72_SCALE)
      CLOCK_SEC_TEXT_SIZE = min((TOP_PANEL_BOTTOM_Y - 16) / _base72_h, 940.0 / _base72_wclk8 if _base72_wclk8 > 0 else 2.1 * FONT72_SCALE)
      # Keep SGV width fitted to 3 digits + mg/dL, with subtle 1.20x vertical boost to fill separator band
      SGV_TEXT_SIZE = min((_mid_h * 1.24) / _base72_h, _sgv_max_w / _base72_w3 if _base72_w3 > 0 else 5.8 * FONT72_SCALE)
      SGV_TEXT_SIZE_Y = min((_mid_h * 1.32) / _base72_h, SGV_TEXT_SIZE * 1.20)
      # Allow tall diff up to 232px cell; per-string draw scales (sx, sy) into diff_max_w x row1_clear_h
      DIFF_TEXT_SIZE = 232.0 / _base72_h
      BOTTOM_VAL_SIZE = min((SCREEN_HEIGHT - BOTTOM_PANEL_DEFAULT_Y - 18) / _base72_h, 2.10 * FONT72_SCALE)
   print("Font scales -> base72_h:", _base72_h, "SGV:", SGV_TEXT_SIZE, "DIFF:", DIFF_TEXT_SIZE, "CLK:", CLOCK_TEXT_SIZE, "BOT:", BOTTOM_VAL_SIZE)
except Exception as e:
   sys.print_exception(e)

response = None

mode = 0 
if config != None and "screen-mode" in config:
   mode = config["screen-mode"]
acceleration = M5.Imu.getAccel()
if acceleration[0] > 1.0: mode = 4 #flip
elif acceleration[0] < -1.0: mode = 0 #normal

firstRun = True

brightness = 1
if config != None and not RESET_BRIGHTNESS_AT_STARTUP: brightness = config["brightness"]
M5.Widgets.setBrightness(brightness)

printCenteredText("Starting...", mode, backgroundColor=M5.Display.COLOR.BLACK, textColor=DARKGREY, clear=True)  

envUnit = None

try: 
   i2c0 = I2C(0, scl=Pin(54), sda=Pin(53), freq=40000)
   envUnit = ENVUnit(i2c=i2c0, type=3) 
   tempStr = "%.0f" % envUnit.read_temperature()
   pressureStr = "%.0f" % envUnit.read_pressure()
   humidityStr = "%.0f" % envUnit.read_humidity()
   print('Temperature:', tempStr)
   print('Pressure:', pressureStr)
   print('Humidity:', humidityStr) 
except Exception as e:
   envUnit = None
   print('Weather Monitoring Unit not found')
   sys.print_exception(e)

if envUnit != None:
   bottomModes = ["weather", "1d", "7d", "30d", "90d"]
else:
   bottomModes = ["1d", "7d", "30d", "90d"]
bottomModeIdx = 0
print('Bottom panel modes:', bottomModes, 'default:', getBottomMode())

rgbUnit = None
try: 
   rgbUnit = RGBUnit((36, 26), 3)
   rgbUnit.set_color(0, M5.Display.COLOR.BLACK)     
   rgbUnit.set_color(1, M5.Display.COLOR.DARKGREY)
   rgbUnit.set_color(2, M5.Display.COLOR.BLACK)
except Exception as e:
   print('RGB Unit not found')
   sys.print_exception(e)

print('Starting ...')
print('System:', sys.implementation)

emergency = False
emergencyPause = 0
shuttingDown = False
backendResponse = None
beeperExecuted = False

touchPadTimer = machine.Timer(0)
touchPadTimer.init(period=100, callback=touchPadCallback)

accelTimer = machine.Timer(3)
accelTimer.init(period=100, callback=accelCallback)

if config == None or config[ap.CONFIG] == 0:
   inApMode = True
   printCenteredText("Connect AP ...", mode, backgroundColor=RED, clear=True)
   print("Connect wifi " + ap.SSID)
   def reboot():
      global shuttingDown 
      print('Restarting after configuration change...')
      WDT(timeout=1000)   
      shuttingDown = True
      printCenteredText("Restarting...", mode, backgroundColor=RED, clear=True)   
   ap.open_access_point(reboot)  
else:
   try: 
     API_ENDPOINT = config["api-endpoint"]
     API_TOKEN = config["api-token"]
     LOCALE = config["locale"]
     MIN = config["min"]
     MAX = config["max"]
     EMERGENCY_MIN = config["emergencyMin"]
     EMERGENCY_MAX = config["emergencyMax"] 
     TIMEZONE = "GMT" + config["timezone"]
     USE_BEEPER = config["beeper"]
     BEEPER_START_TIME = config["beeperStartTime"]
     BEEPER_END_TIME = config["beeperEndTime"]
     OLD_DATA = config["oldData"]
     OLD_DATA_EMERGENCY = config.get("oldDataEmergency", config.get("oldDataEmergenc", 1440))

     if MIN < 30: MIN=30
     if MAX < 100: MAX=100
     if EMERGENCY_MIN < 30 or MIN <= EMERGENCY_MIN: EMERGENCY_MIN=MIN-10
     if EMERGENCY_MAX < 100 or MAX >= EMERGENCY_MAX: EMERGENCY_MAX=MAX+10  
     if len(API_ENDPOINT) == 0: raise Exception("Empty api-endpoint parameter")
     if USE_BEEPER != 1 and USE_BEEPER != 0: USE_BEEPER=1
     if TIMEZONE_RE.search(TIMEZONE) == None: TIMEZONE="GMT+0:00"
     if OLD_DATA < 10: OLD_DATA=10
     if OLD_DATA_EMERGENCY < 15: OLD_DATA_EMERGENCY=15

     timeStr = TIMEZONE[4:]
     [HH, MM] = [int(i) for i in timeStr.split(':')]
     secondsDiff = HH * 3600 + MM * 60
     if TIMEZONE[3] == "-": secondsDiff = secondsDiff * -1
     print('Setting local time seconds diff from UTC:', secondsDiff) 
   except Exception as e:
     sys.print_exception(e)
     saveError(e)
     config[ap.CONFIG] = 0
     ap.saveConfigFile(config)
     printCenteredText("Fix config!", mode, backgroundColor=RED, clear=True)
     time.sleep(2)
     WDT(timeout=1000)
     shuttingDown = True
     printCenteredText("Restarting...", mode, backgroundColor=RED, clear=True)
     while True:
       time.sleep(0.5)

# from here code runs only if application is properly configured

try:
  try:
    hw_wdt = WDT(timeout=HW_WDT_TIMEOUT_MS)
    print("Hardware WDT enabled (" + str(HW_WDT_TIMEOUT_MS) + "ms)")
  except Exception as we:
    hw_wdt = None
    print("Hardware WDT unavailable:", we)

  if not connectToWifi():
    printCenteredText("Wifi not connected! Restarting...", mode, backgroundColor=M5.Display.COLOR.BLACK, textColor=DARKGREY, clear=True)
    for _ in range(10):
      _feedWdt()
      time.sleep(1)
    machine.reset()

  printCenteredText("Setting time...", mode, backgroundColor=M5.Display.COLOR.BLACK, textColor=DARKGREY)
  print('Connecting NTP pools...')
  now_datetime = syncNtpTime(max_attempts=10)
  if now_datetime is None:
    try:
      now_datetime = getRtcDatetime()
      print("NTP failed at boot; continuing with existing valid RTC:", now_datetime)
      lastNtpSync = 0
    except Exception:
      printCenteredText("NTP failed! Restarting...", mode, backgroundColor=M5.Display.COLOR.BLACK, textColor=DARKGREY, clear=True)
      for _ in range(5):
        _feedWdt()
        time.sleep(1)
      machine.reset()
  else:
    lastNtpSync = utime.time()
  startTime = utime.time()
  print("\nCurrent UTC datetime " + str(now_datetime))

  printCenteredText("Loading data...", mode, backgroundColor=M5.Display.COLOR.BLACK, textColor=DARKGREY) 

  sgvDict = readSgvFile()
  dictLen = len(sgvDict)
  print("Loaded " + str(dictLen) + " sgv entries")

  for _iv in STATS_INTERVALS:
    statsCache[_iv] = readStatsFile(statsFilename(_iv))
  print("Loaded cached stats:", {f"{k}d": (statsCache[k] != None) for k in STATS_INTERVALS})

  localtimeTimer = machine.Timer(2)
  localtimeTimer.init(period=1000, callback=localtimeCallback)

  #main method and threads

  _thread.start_new_thread(emergencyMonitor, ())
  _thread.start_new_thread(backendMonitor, ())
except Exception as e:
  sys.print_exception(e)
  saveError(e, "boot_fatal")
  printCenteredText("Boot error! Restarting...", mode, backgroundColor=M5.Display.COLOR.BLACK, textColor=DARKGREY, clear=True)
  time.sleep(10)
  machine.reset()