#UiFlow2 https://uiflow-micropython.readthedocs.io/en/develop/

import M5
import gc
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
MODES = ["full_all", "full_date", "full_battery", "basic", "flip_full_all", "flip_full_date", "flip_full_battery", "chart", "flip_chart"]
SGVDICT_FILE = 'sgvdict.txt'
RESPONSE_FILE = 'response.json'
STATS_1D_FILE = 'stats1d.json'
STATS_7D_FILE = 'stats7d.json'
STATS_REFRESH_INTERVAL_SEC = 900 # Refresh secondary stats interval every 15 minutes
BOTTOM_PANEL_DEFAULT_Y = 547
POLL_INTERVAL_SEC = 60 # 1-minute interval for dateStr refresh
REQUEST_TIMEOUT_SEC = 10 # Fast HTTP request timeout for dateStr refresh
EXPECTED_INTERVAL_SEC = 300 # Expected SGV reading arrival interval (5 minutes)
LEAD_TIME_SEC = 5 # Wake up 5s before expected arrival for targeted poll
TARGET_TIMEOUT_SEC = 25 # Short wait timeout for arrival window request
MAX_SAVED_ENTRIES = 10
YEAR = 2025
SCREEN_WIDTH = 1280
SCREEN_HEIGHT = 720
MIN_SWIPE_DIST = 250  # Minimum distance in pixels to count as a swipe

SHOW_SECONDS = False
RESET_BRIGHTNESS_AT_STARTUP = True
MUCH_TOO_OLD_DATA = 70 #mins

#M5.Display.COLOR
#Decimal = (Red × 65536) + (Green × 256) + Blue
DARKGREY = 8421504 # 128 × 65536 + 128 × 256 + 128  
ORANGE = 10050560 # 153 × 65536 + 92 × 256 + 0
RED = 8388608 # 128 x 65536 + 0 × 256 + 0
DARKGREEN = 16384 # 0 x 65536 + 64 x 256 + 0
VERY_LOW_RED = 11796480 # 180 × 65536 + 0 × 256 + 0
VERY_HIGH_ORANGE = 11812864 # 180 × 65536 + 64 × 256 + 0
TRACK_GREY = 2631720 # 40 × 65536 + 40 × 256 + 40

drawScreenLock = _thread.allocate_lock()

prevStr = {}
stats1d = None
stats7d = None
lastStats1dFetch = 0
lastStats7dFetch = 0
lastStatsDay = None
bottomModes = ["7d", "1d"]
bottomModeIdx = 0
bottomPanelY = BOTTOM_PANEL_DEFAULT_Y
bottomPanelDirty = False
lastNoNetwork = False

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
  [yyyy, mm, dd] = [int(i) for i in date_str.split('T')[0].split('-')]
  [HH, MM, SS] = [int(i) for i in date_str.split('T')[1].split(':')]
  return (yyyy, mm, dd, HH, MM, SS, 0, 0)    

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

def getBottomMode():
  global bottomModes, bottomModeIdx
  if not bottomModes:
    return "7d"
  return bottomModes[bottomModeIdx % len(bottomModes)]

def cycleBottomMode():
  global bottomModes, bottomModeIdx
  if len(bottomModes) > 1:
    bottomModeIdx = (bottomModeIdx + 1) % len(bottomModes)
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

def saveError(e):
  now = utime.ticks_cpu()
  filename = "error" + str(now) + ".txt"
  with open(filename, 'w') as file:
    sys.print_exception(e, file)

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
    
  M5.Display.setTextColor(textColor, backgroundColor)
    
  w = M5.Display.textWidth(msg)
  f = M5.Display.fontHeight()
  x = int((SCREEN_WIDTH-w)/2)
  y = int((SCREEN_HEIGHT-f)/2)

  M5.Display.drawString(msg, x, y)

def printText(msg, x, y, font=None, backgroundColor=M5.Display.COLOR.BLACK, textColor=DARKGREY, rotate=-1, silent=False):
  if rotate > 0:
    M5.Display.setRotation(rotate)  
    
  if font != None:       
    M5.Display.setFont(font)

  #TODO set different text color depending on screen brightness  
    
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
      if not useLock and not drawScreenLock.locked():
        locked = drawScreenLock.acquire()
      if locked or useLock:
        M5.Display.setFont(M5.Display.FONTS.DejaVu72)  
        M5.Display.setTextSize(3)
        w = M5.Display.textWidth(timeStr)
        y = 15
        if "timeStr" in prevStr and len(prevStr["timeStr"]) > len(timeStr):
          f = M5.Display.fontHeight()
          wp = M5.Display.textWidth("00:00:00")
          M5.Display.fillRect(int((SCREEN_WIDTH-wp)/2), y, wp, f, M5.Display.COLOR.BLACK)
        printText(timeStr, int((SCREEN_WIDTH-w)/2), y, silent=silent)  
        M5.Display.setTextSize(1)
        if not useLock and locked:
          drawScreenLock.release()
      prevStr["timeStr"] = timeStr    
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
      if not useLock and not drawScreenLock.locked():
        locked = drawScreenLock.acquire()
      
      if locked or useLock:
        batteryLevelStr = f"{batteryLevel}%"
        M5.Display.setFont(M5.Display.FONTS.DejaVu40)  
        M5.Display.setTextSize(1)
        w = M5.Display.textWidth(batteryLevelStr) 
        fh = M5.Display.fontHeight()
        y = 170
        wo = M5.Display.textWidth("100%")
        
        # Dynamically center indicator to the current text width
        x = int(SCREEN_WIDTH - w/2 - 20 - 25/2)
        
        # Comprehensive clear: cover max possible area where text or indicator could be
        leftmost_x = int(SCREEN_WIDTH - wo - 20 - 10) # 10 is margin for frame
        M5.Display.fillRect(leftmost_x, 15, SCREEN_WIDTH - leftmost_x, y+fh-15+5, M5.Display.COLOR.BLACK)

        if batteryLevel <= 20: textcolor=RED
        elif batteryLevel <= 50: textcolor=ORANGE
        else: textcolor=DARKGREY 
        printText(batteryLevelStr, SCREEN_WIDTH-w-20, y, font=M5.Display.FONTS.DejaVu40, textColor=textcolor, silent=silent)
        
        b = y-40
        nb = int(b/100*batteryLevel)
        if batteryLevel <= 20: color=RED
        elif batteryLevel <= 50: color=ORANGE
        else: color=DARKGREEN
        
        # Draw frame if charging 
        if isCharging and batteryLevel < 100:
          M5.Display.drawRect(x-5, 20-5, 25+10, b+10, DARKGREY)
          M5.Display.drawRect(x-4, 20-4, 25+8, b+8, DARKGREY)
        else:
          # Clear frame area (redundant due to fillRect BLACK, but safe)
          M5.Display.drawRect(x-5, 20-5, 25+10, b+10, M5.Display.COLOR.BLACK)
          M5.Display.drawRect(x-4, 20-4, 25+8, b+8, M5.Display.COLOR.BLACK)
          
        # Draw battery bar (width 25)
        M5.Display.fillRect(x, 20, 25, b, DARKGREY)
        M5.Display.fillRect(x, 20+b-nb, 25, nb, color)
        
        if not useLock and locked:
          drawScreenLock.release()
      
      prevStr["batteryLevel"] = batteryLevel
      prevStr["isCharging"] = isCharging
  except Exception as e:
    sys.print_exception(e)
    saveError(e)

def readEnvValues():
  global envUnit
  t_str = "--"
  p_str = "---"
  h_str = "--"
  try:
    if envUnit != None:
      t_str = "%.0f" % envUnit.read_temperature()
      p_str = "%.0f" % envUnit.read_pressure()
      h_str = "%.0f" % envUnit.read_humidity()
  except Exception as e:
    sys.print_exception(e)
  return t_str, p_str, h_str

def drawTirDividerBar(y_line, stats_data, noNetwork=False):
  bar_x = 10
  bar_w = SCREEN_WIDTH - 20
  bar_h = 10
  bar_y = y_line - 4

  readings = stats_data.get("readings", 0) if isinstance(stats_data, dict) else 0
  metrics = stats_data.get("cgmMetrics") if isinstance(stats_data, dict) else None
  if readings <= 0 or not isinstance(metrics, dict):
    M5.Display.drawLine(10, y_line, SCREEN_WIDTH - 10, y_line, DARKGREY)
    return

  vlow = metrics.get("veryLowCount", 0) or 0
  below = metrics.get("belowRangeCount", 0) or 0
  low_only = max(0, below - vlow)
  in_rng = metrics.get("inRangeCount", 0) or 0
  vhigh = metrics.get("veryHighCount", 0) or 0
  above = metrics.get("aboveRangeCount", 0) or 0
  high_only = max(0, above - vhigh)

  segments = [
    (vlow, DARKGREY if noNetwork else VERY_LOW_RED),
    (low_only, DARKGREY if noNetwork else RED),
    (in_rng, DARKGREY if noNetwork else DARKGREEN),
    (high_only, DARKGREY if noNetwork else ORANGE),
    (vhigh, DARKGREY if noNetwork else VERY_HIGH_ORANGE),
  ]
  non_zero = [(c, col) for (c, col) in segments if c > 0]
  if not non_zero:
    M5.Display.drawLine(10, y_line, SCREEN_WIDTH - 10, y_line, DARKGREY)
    return

  M5.Display.fillRect(bar_x, bar_y, bar_w, bar_h, TRACK_GREY)
  cur_x = bar_x
  for idx, (cnt, col) in enumerate(non_zero):
    if idx == len(non_zero) - 1:
      seg_w = (bar_x + bar_w) - cur_x
    else:
      seg_w = max(4, int(round(bar_w * cnt / readings)))
      if cur_x + seg_w > bar_x + bar_w:
        seg_w = (bar_x + bar_w) - cur_x
    if seg_w > 0:
      draw_w = seg_w - (2 if idx < len(non_zero) - 1 and seg_w > 6 else 0)
      M5.Display.fillRect(cur_x, bar_y, draw_w, bar_h, col)
      cur_x += seg_w

  # 70% clinical Time-in-Range target tick
  tick_x = bar_x + int(bar_w * 0.70)
  M5.Display.drawLine(tick_x, bar_y - 2, tick_x, bar_y + bar_h + 1, DARKGREY)

def drawBottomPanel(useLock=False, noNetwork=False, forceClear=False):
  global prevStr, mode, bottomPanelY, bottomPanelDirty, tempStr, pressureStr, humidityStr, stats1d, stats7d, MIN, MAX

  current_mode = getBottomMode()
  if current_mode == "weather":
    tempStr, pressureStr, humidityStr = readEnvValues()
    stateKey = ("weather", tempStr, pressureStr, humidityStr)
  else:
    data = stats7d if current_mode == "7d" else stats1d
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
    if drawScreenLock.locked():
      bottomPanelDirty = True
      return
    locked = drawScreenLock.acquire()

  if locked or useLock:
    try:
      rotate = 3 if mode >= 4 else 1
      M5.Display.setRotation(rotate)

      clear_y = max(0, bottomPanelY - 6)
      M5.Display.fillRect(0, clear_y, SCREEN_WIDTH, SCREEN_HEIGHT - clear_y, M5.Display.COLOR.BLACK)

      y_base = bottomPanelY + 10
      M5.Display.setFont(M5.Display.FONTS.DejaVu72)
      M5.Display.setTextSize(1.5)
      f_val = M5.Display.fontHeight()
      y_val = int(y_base + (SCREEN_HEIGHT - y_base - f_val) / 2) + 5
      fy_unit = int(y_val + (SCREEN_HEIGHT - y_val) / 2) - 20 - 5

      if current_mode == "weather":
        M5.Display.drawLine(10, bottomPanelY, SCREEN_WIDTH - 10, bottomPanelY, DARKGREY)

        # Left: temperature
        M5.Display.setFont(M5.Display.FONTS.DejaVu72)
        M5.Display.setTextSize(1.5)
        w = M5.Display.textWidth(tempStr)
        printText(tempStr, 20, y_val, silent=True)
        printText(TEMPC_LABEL, 20 + w, fy_unit, font=M5.Display.FONTS.DejaVu40, silent=True)

        # Center: pressure
        M5.Display.setFont(M5.Display.FONTS.DejaVu72)
        M5.Display.setTextSize(1.5)
        w = M5.Display.textWidth(pressureStr)
        px = int((SCREEN_WIDTH - w) / 2) - 60
        printText(pressureStr, px, y_val, silent=True)
        printText(HPA_LABEL, px + w, fy_unit, font=M5.Display.FONTS.DejaVu40, silent=True)

        # Right: humidity
        M5.Display.setFont(M5.Display.FONTS.DejaVu72)
        M5.Display.setTextSize(1.5)
        w = M5.Display.textWidth(humidityStr)
        printText(humidityStr, SCREEN_WIDTH - w - 20 - 90, y_val, silent=True)
        printText(HUMIDITY_LABEL, SCREEN_WIDTH - 20 - 90, fy_unit, font=M5.Display.FONTS.DejaVu40, silent=True)
      else:
        drawTirDividerBar(bottomPanelY, data, noNetwork=noNetwork)

        # Stacked two-line label metrics in DejaVu40 (textSize=1)
        M5.Display.setFont(M5.Display.FONTS.DejaVu40)
        M5.Display.setTextSize(1)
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
        M5.Display.setTextSize(1.5)
        w_tir = M5.Display.textWidth(tirStr)
        w_avg = M5.Display.textWidth(avgStr)
        w_cv = M5.Display.textWidth(cvStr)

        # Left slot: Time in Range (TIR % 7d / 1d)
        tir_x = 20
        printText(tirStr, tir_x, y_val, font=M5.Display.FONTS.DejaVu72, textColor=tirColor, silent=True)
        M5.Display.setTextSize(1)
        printText(tir_lbl_top, tir_x + w_tir + 10, lbl_top_y, font=M5.Display.FONTS.DejaVu40, textColor=DARKGREY, silent=True)
        printText(tir_lbl_bot, tir_x + w_tir + 10, lbl_bot_y, font=M5.Display.FONTS.DejaVu40, textColor=DARKGREY, silent=True)

        # Center slot: Average SGV
        avg_total_w = w_avg + 10 + avg_lbl_w
        avg_x = int((SCREEN_WIDTH - avg_total_w) / 2)
        M5.Display.setTextSize(1.5)
        printText(avgStr, avg_x, y_val, font=M5.Display.FONTS.DejaVu72, textColor=avgColor, silent=True)
        M5.Display.setTextSize(1)
        printText(avg_lbl_top, avg_x + w_avg + 10, lbl_top_y, font=M5.Display.FONTS.DejaVu40, textColor=DARKGREY, silent=True)
        printText(avg_lbl_bot, avg_x + w_avg + 10, lbl_bot_y, font=M5.Display.FONTS.DejaVu40, textColor=DARKGREY, silent=True)

        # Right slot: Variability (CV %)
        cv_total_w = w_cv + 10 + cv_lbl_w
        cv_x = SCREEN_WIDTH - 20 - cv_total_w
        M5.Display.setTextSize(1.5)
        printText(cvStr, cv_x, y_val, font=M5.Display.FONTS.DejaVu72, textColor=cvColor, silent=True)
        M5.Display.setTextSize(1)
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
  global response, mode, brightness, emergency, emergencyPause, MIN, MAX, EMERGENCY_MIN, EMERGENCY_MAX, startTime, rgbUnit, secondsDiff, OLD_DATA, OLD_DATA_EMERGENCY, envUnit, humidityStr, pressureStr, tempStr, firstRun, prevStr, bottomPanelY, lastNoNetwork
  
  #1280 x 720
  
  now_datetime = getRtcDatetime()
    
  locked = drawScreenLock.acquire()

  if locked: 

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

    emergencyNew = None
  
    if tooOld: backgroundColor=DARKGREY; emergencyNew=False
    elif sgv <= EMERGENCY_MIN: backgroundColor=RED; emergencyNew=(utime.time() > emergencyPause and not tooOld)  
    elif sgv >= (MIN-10) and sgv < MIN and directionStr.endswith("Up"): backgroundColor=DARKGREEN; emergencyNew=False
    elif sgv > EMERGENCY_MIN and sgv < MIN: backgroundColor=RED; emergencyNew=False
    elif sgv >= MIN and sgv <= MAX: backgroundColor=DARKGREEN; emergencyNew=False 
    elif sgv > MAX and sgv <= (MAX+10) and directionStr.endswith("Down"): backgroundColor=DARKGREEN; emergencyNew=False
    elif sgv > MAX and sgv <= EMERGENCY_MAX: backgroundColor=ORANGE; emergencyNew=False
    elif sgv > EMERGENCY_MAX: backgroundColor=ORANGE; emergencyNew=(utime.time() > emergencyPause and not tooOld)  
  
    #battery level emergency
    batteryLevel = getBatteryLevel()
    if batteryLevel < 0: batteryLevel = 0 
    elif batteryLevel > 100: batteryLevel = 100 

    uptime = utime.time() - startTime  
    if (batteryLevel < 10 and batteryLevel > 0 and uptime > 300) and (utime.time() > emergencyPause) and not M5.Power.isCharging(): 
      emergencyNew = True

    #old data emergency
    if utime.time() > emergencyPause and isOlderThan(sgvDateStr, OLD_DATA_EMERGENCY, now):
      emergencyNew = True
      clear = True   

    emergency = emergencyNew  

    if not emergency and rgbUnit != None:
      rgbUnit.set_color(0, M5.Display.COLOR.BLACK)
      rgbUnit.set_color(1, backgroundColor)
      rgbUnit.set_color(2, M5.Display.COLOR.BLACK)

    if not noNetwork  and "ago" in newestEntry: 
      dateStr = newestEntry['ago']
    else:   
      dateStr = sgvDateStr.replace("T", " ")[:-3] #remove seconds
  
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
 
    M5.Display.setFont(M5.Display.FONTS.DejaVu72)  
    M5.Display.setTextSize(4)
    x = 10
    w = M5.Display.textWidth(sgvStr) 
    f = M5.Display.fontHeight()
    y = int((SCREEN_HEIGHT - f) / 2) + 30

    #draw separator line
    if clear:
      M5.Display.drawLine(10, y, SCREEN_WIDTH-10, y, DARKGREY)
    
    #draw sgv
    y += 30
    drawSgv = False
    if ("sgvStr" in prevStr and prevStr["sgvStr"] != sgvStr) or ("sgvStrColor" in prevStr and prevStr["sgvStrColor"] != backgroundColor):
       M5.Display.fillRect(x, y, M5.Display.textWidth("8888")-40, f, M5.Display.COLOR.BLACK)
       drawSgv = True
    if drawSgv or "sgvStr" not in prevStr:  
       printText(sgvStr, x, y, textColor=backgroundColor)
    M5.Display.setTextSize(1)
    
    ly = y+f-100
    M5.Display.setFont(M5.Display.FONTS.DejaVu40)
    sgvLabelRight = x + w + M5.Display.textWidth(SGV_LABEL)
    if drawSgv or "sgvStr" not in prevStr:  
       printText(SGV_LABEL, x+w, ly, font=M5.Display.FONTS.DejaVu40)
    
    prevStr["sgvStr"] = sgvStr
    prevStr["sgvStrColor"] = backgroundColor

    #draw sgv diff
    radius = 60
    gap = 0
    M5.Display.setFont(M5.Display.FONTS.DejaVu72)  
    M5.Display.setTextSize(2)
    f = M5.Display.fontHeight()
    w = M5.Display.textWidth(sgvDiffStr)
    x = SCREEN_WIDTH - 20 - (2*radius) - gap - w
    drawSgvDiff = False
    if "sgvDiffStr" in prevStr:
       fx = SCREEN_WIDTH - 20 - (2*radius) - gap - M5.Display.textWidth(prevStr["sgvDiffStr"])
       if prevStr["sgvDiffStr"] != sgvDiffStr:
         M5.Display.fillRect(fx, y, M5.Display.textWidth(prevStr["sgvDiffStr"]), f+5, M5.Display.COLOR.BLACK)
         drawSgvDiff = True
    if drawSgvDiff or "sgvDiffStr" not in prevStr:  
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
       printText(sgvDiffStr, x, y+20, textColor=sgvDiffColor)
    M5.Display.setTextSize(1)
    lx = x
    prevStr["sgvDiffStr"] = sgvDiffStr
    
    #draw arrow
    x += w + gap + radius
    y += int(f / 2) 

    if "directionStr" not in prevStr or prevStr["directionStr"] != directionStr or "directionStrColor" not in prevStr or prevStr["directionStrColor"] != arrowColor:     
       if directionStr == 'DoubleUp': drawArrow(x, y+20, radius=radius, color=arrowColor, is_double=True)
       elif directionStr == 'DoubleDown': drawArrow(x, y+20, radius=radius, angle_degrees=180, color=arrowColor, is_double=True) 
       elif directionStr == 'SingleUp': drawArrow(x, y+20, radius=radius, color=arrowColor)
       elif directionStr == 'SingleDown': drawArrow(x, y+20, radius=radius, angle_degrees=180, color=arrowColor)
       elif directionStr == 'Flat': drawArrow(x, y+20, radius=radius, angle_degrees=90, color=arrowColor)
       elif directionStr == 'FortyFiveUp': drawArrow(x, y+20, radius=radius, angle_degrees=45, color=arrowColor)
       elif directionStr == 'FortyFiveDown': drawArrow(x, y+20, radius=radius, angle_degrees=135, color=arrowColor)
    prevStr["directionStr"] = directionStr
    prevStr["directionStrColor"] = arrowColor

    #draw dateStr
    M5.Display.setFont(M5.Display.FONTS.DejaVu40)
    w = int(max(280, M5.Display.textWidth(dateStr) if dateStr else 280) * 1.2)
    x = lx + int((SCREEN_WIDTH-lx-w)/2)
    x = min(x, SCREEN_WIDTH - 10 - w)
    fh = M5.Display.fontHeight()

    try:
       the_date = getDateTuple(sgvDateStr)
       diff_sec = max(0, now - utime.mktime(the_date))
       minutes_ago = int(diff_sec // 60)
    except Exception:
       minutes_ago = 0

    # Multi-phase indicator:
    # Phase 1 (0 to 5 mins): 1 line per min in DARKGREY (unfilled = DARKGREY frame)
    # Phase 2 (5 to 10 mins): Overdue minutes overwrite segments in ORANGE (1 overdue min per line)
    # Phase 3 (10 to 70 mins): 10-minute blocks in RED (unfilled = RED frame)
    # Phase 4 (70+ mins): 5 empty RED frames
    if minutes_ago < 5:
       lineState = f"norm_{minutes_ago}"
    elif minutes_ago < 10:
       lineState = f"overdue_{minutes_ago}"
    elif minutes_ago < MUCH_TOO_OLD_DATA:
       red_blocks = min(5, minutes_ago // 10)
       lineState = f"stale_{red_blocks}"
    else:
       lineState = "dead_0"

    drawDateLines = False
    
    seg_h = 25
    seg_y = ly + int((fh - seg_h) / 2)

    if "dateStr" in prevStr and prevStr["dateStr"] != lineState:
       clear_x = sgvLabelRight + 10 #10 pixels right from SGV_LABEL
       clear_w = SCREEN_WIDTH - clear_x
       clear_y = min(ly - 5, seg_y - 5)
       clear_h = max(fh + 10, seg_h + 10)
       M5.Display.fillRect(clear_x, clear_y, clear_w, clear_h, M5.Display.COLOR.BLACK)
       drawDateLines = True

    if drawDateLines or "dateStr" not in prevStr:
       gap = 14
       seg_w = int((w - 4 * gap) / 5)

       if minutes_ago < 5:
          for i in range(5):
             seg_x = x + i * (seg_w + gap)
             if i < minutes_ago:
                M5.Display.fillRect(seg_x, seg_y, seg_w, seg_h, DARKGREY)
             else:
                M5.Display.drawRect(seg_x, seg_y, seg_w, seg_h, DARKGREY)
                M5.Display.drawRect(seg_x + 1, seg_y + 1, seg_w - 2, seg_h - 2, DARKGREY)
       elif minutes_ago < 10:
          overdue_mins = minutes_ago - 5
          for i in range(5):
             seg_x = x + i * (seg_w + gap)
             if i < overdue_mins:
                M5.Display.fillRect(seg_x, seg_y, seg_w, seg_h, ORANGE)
             else:
                M5.Display.fillRect(seg_x, seg_y, seg_w, seg_h, DARKGREY)
       elif minutes_ago < MUCH_TOO_OLD_DATA:
          red_blocks = min(5, minutes_ago // 10)
          for i in range(5):
             seg_x = x + i * (seg_w + gap)
             if i < red_blocks:
                M5.Display.fillRect(seg_x, seg_y, seg_w, seg_h, RED)
             else:
                M5.Display.drawRect(seg_x, seg_y, seg_w, seg_h, RED)
                M5.Display.drawRect(seg_x + 1, seg_y + 1, seg_w - 2, seg_h - 2, RED)
       else:
          # After 70 mins (MUCH_TOO_OLD_DATA): 5 empty RED frames
          for i in range(5):
             seg_x = x + i * (seg_w + gap)
             M5.Display.drawRect(seg_x, seg_y, seg_w, seg_h, RED)
             M5.Display.drawRect(seg_x + 1, seg_y + 1, seg_w - 2, seg_h - 2, RED)

    prevStr["dateStr"] = lineState

    #draw bottom panel (weather / 7d stats / 1d stats)
    y += f + 55
    bottomPanelY = y
    lastNoNetwork = noNetwork
    drawBottomPanel(useLock=True, noNetwork=noNetwork, forceClear=clear)

    if firstRun: firstRun = False

    drawScreenLock.release()
    print("Printing screen finished in " + str((utime.time() - s)) + " secs ...")  
  else:    
    print("Printing locked!")

# ------

def connectToWifi(printText = True):
  global wifi_ssid, wifi_password, config, mode
  nic = network.WLAN(network.STA_IF)
  nic.active(True)
  
  if nic.isconnected():
    return True

  if printText == True:
    printCenteredText("Scanning wifi...", mode, backgroundColor=DARKGREY)
  
  wifi_password = None
  wifi_ssid = None  
  
  retry = 0
  while wifi_password == None and retry < 10:
    try: 
      nets = nic.scan()
      for result in nets:
        security_type = result[4]
        is_hidden = result[5]
        if security_type > 0 and is_hidden == 0:
          temp_ssid = result[0].decode()
          for wifi_entry in config.get("wifi", []):
            if wifi_entry.get("ssid") == temp_ssid:
              wifi_ssid = temp_ssid
              wifi_password = wifi_entry.get("password")
              break
        if wifi_password != None: break
    except Exception as e:
      sys.print_exception(e)
      saveError(e)
    
    if wifi_password == None:
      retry += 1
      time.sleep(1)

  if wifi_password != None:
    if printText == True:
       printCenteredText("Connecting wifi...", mode, backgroundColor=DARKGREY) 
    print('Connecting wifi ' + wifi_ssid)
    nic.connect(wifi_ssid, wifi_password)
    # Wait up to 10 seconds for connection
    for _ in range(40):
      if nic.isconnected():
        print("WiFi connected.")
        return True
      time.sleep(0.25)
  return False

def fetchStatsInterval(interval, local_day):
  global API_ENDPOINT, API_TOKEN, LOCALE, TIMEZONE, stats1d, stats7d, lastStats1dFetch, lastStats7dFetch, lastStatsDay
  resp = None
  try:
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
        now_ts = utime.time()
        if interval == 7:
          stats7d = data
          lastStats7dFetch = now_ts
          saveStatsFile(STATS_7D_FILE, data)
        else:
          stats1d = data
          lastStats1dFetch = now_ts
          saveStatsFile(STATS_1D_FILE, data)
        lastStatsDay = local_day
        return True
    else:
      print(f"Stats ({interval}d) status code: {resp.status_code}")
  except Exception as e:
    sys.print_exception(e)
  finally:
    if resp != None:
      try: resp.close()
      except: pass
  return False

def backendMonitor():
  global response, API_ENDPOINT, API_TOKEN, LOCALE, TIMEZONE, startTime, sgvDict, secondsDiff, backendResponse, mode, wifi_ssid, wifi_password, stats1d, stats7d, lastStats1dFetch, lastStats7dFetch, lastStatsDay
  lastid = -1
  last_entry_time = -1
  retry_count = 0
  
  while True:
    try:
      # Check and reconnect WiFi if needed
      if not network.WLAN(network.STA_IF).isconnected():
        print("WiFi connection lost. Attempting to reconnect...")
        if not connectToWifi(printText = False):
            print("Reconnection failed. Retrying in 10s...")
            time.sleep(10)
            continue

      printTime((utime.time() - startTime), prefix="Uptime is")
      s = utime.time()

      # Calculate time relative to the last known SGV reading
      now_datetime = getRtcDatetime()
      now = utime.mktime((now_datetime[0], now_datetime[1], now_datetime[2], now_datetime[3], now_datetime[4], now_datetime[5], 0, 0)) + secondsDiff
      local_day = utime.localtime(now)[:3]
      day_changed = (lastStatsDay is not None and local_day != lastStatsDay)
      diff = max(0, now - last_entry_time) if last_entry_time > 0 else 0
      time_until_target = EXPECTED_INTERVAL_SEC - diff

      # Target window: if near 5-minute expected arrival (~5s before) or reading is overdue
      in_arrival_window = (lastid != -1 and (time_until_target <= LEAD_TIME_SEC or diff >= EXPECTED_INTERVAL_SEC))

      active_interval = 7 if getBottomMode() == "7d" else 1
      active_stats = stats7d if active_interval == 7 else stats1d
      need_all = (lastid == -1 or in_arrival_window or day_changed or active_stats is None)

      if in_arrival_window:
        current_timeout_sec = TARGET_TIMEOUT_SEC if retry_count == 0 else 15
        backend_url = f"{API_ENDPOINT}/entries.json?action=all&count=10&interval={active_interval}&cgmMetrics=true&waitfornextid={lastid}&timeout={current_timeout_sec * 1000}"
        backendResponseTimeout = current_timeout_sec + 5
        print(f"Calling backend (arrival window + {active_interval}d stats, waitfornextid={lastid}, timeout={current_timeout_sec}s)...")
      elif need_all:
        backend_url = f"{API_ENDPOINT}/entries.json?action=all&count=10&interval={active_interval}&cgmMetrics=true"
        backendResponseTimeout = REQUEST_TIMEOUT_SEC
        print(f"Calling backend (entries + {active_interval}d stats, retry={retry_count})...")
      else:
        backend_url = f"{API_ENDPOINT}/entries.json?count=10"
        backendResponseTimeout = REQUEST_TIMEOUT_SEC
        print(f"Calling backend (1-min dateStr refresh, retry={retry_count})...")

      backendResponse = requests2.get(
        backend_url, 
        headers={"api-secret": API_TOKEN, "accept-language": LOCALE, "accept-charset": "ascii", "x-gms-tz": TIMEZONE},
        timeout=backendResponseTimeout
      )
      
      print("Response status code:", backendResponse.status_code)
      if backendResponse.status_code == 200:
        retry_count = 0 # Reset retries on success
        raw_response = backendResponse.json()
        backendResponse.close()
        gc.collect()
        printTime((utime.time() - s), prefix="Received in")

        if isinstance(raw_response, dict) and "entries" in raw_response:
          entries_list = raw_response.get("entries")
          new_stats = raw_response.get("stats")
          if isinstance(new_stats, dict) and "error" not in new_stats:
            now_ts = utime.time()
            if active_interval == 7:
              stats7d = new_stats
              lastStats7dFetch = now_ts
              saveStatsFile(STATS_7D_FILE, new_stats)
            else:
              stats1d = new_stats
              lastStats1dFetch = now_ts
              saveStatsFile(STATS_1D_FILE, new_stats)
            lastStatsDay = local_day
        else:
          entries_list = raw_response
        
        if entries_list and len(entries_list) > 0:
          response = entries_list
          new_id = response[0]["id"]
          is_new_entry = (new_id != lastid)
          
          the_date = getDateTuple(response[0]["date"])
          last_entry_time = utime.mktime(the_date)
          
          if is_new_entry:
            lastid = new_id
            sgv = response[0]["sgv"]
            sgvDate = response[0]["date"]
            print("Sgv:", sgv)
            print("Direction:", response[0]["direction"])
            print("Read: " + sgvDate + " (" + TIMEZONE + ")")
            sgvDiff = 0
            if len(response) > 1: sgvDiff = sgv - response[1]["sgv"]
            print("Sgv diff from previous read:", sgvDiff)
            _thread.start_new_thread(persistEntries, ())
            
          drawScreen(response[0], clear=False)

          # Keep the secondary stats interval (7d or 1d) warm for instant tap switching
          now_ts = utime.time()
          other_interval = 1 if active_interval == 7 else 7
          other_stats = stats1d if other_interval == 1 else stats7d
          other_last_fetch = lastStats1dFetch if other_interval == 1 else lastStats7dFetch
          if other_stats is None or day_changed or (now_ts - other_last_fetch) >= STATS_REFRESH_INTERVAL_SEC:
            if fetchStatsInterval(other_interval, local_day):
              if getBottomMode() == f"{other_interval}d":
                drawBottomPanel(useLock=False, noNetwork=False)
          
          # Compute next sleep duration based on time until next 5-minute SGV reading
          now_datetime = getRtcDatetime()
          now = utime.mktime((now_datetime[0], now_datetime[1], now_datetime[2], now_datetime[3], now_datetime[4], now_datetime[5], 0, 0)) + secondsDiff
          diff = max(0, now - last_entry_time)
          time_until_target = EXPECTED_INTERVAL_SEC - diff
          
          if is_new_entry:
            sleep_time = POLL_INTERVAL_SEC
          elif time_until_target <= 0:
            # Overdue reading, short pause before re-checking
            sleep_time = 10
          elif time_until_target <= (POLL_INTERVAL_SEC + LEAD_TIME_SEC):
            # Wake up right before the expected reading arrives
            sleep_time = max(5, time_until_target - LEAD_TIME_SEC)
          else:
            # Normal 1-minute dateStr interval
            elapsed = utime.time() - s
            sleep_time = max(5, POLL_INTERVAL_SEC - elapsed)
            
          print(f"Next check in {sleep_time}s (next SGV in ~{time_until_target}s)...")
          time.sleep(sleep_time)
        else:
          time.sleep(POLL_INTERVAL_SEC)
      else:
        raise ValueError("Backend response error code " + str(backendResponse.status_code))   
        
    except Exception as e:
      if backendResponse != None: 
        try: backendResponse.close()
        except: pass
      
      retry_count += 1
      sys.print_exception(e)
      
      if response == None: readResponseFile()
      try: 
        if response != None and len(response) >= 1: 
          drawScreen(response[0], noNetwork=True, clear=False)
        else:
          printCenteredText("Network error! Please wait.", mode, backgroundColor=RED, clear=True)
      except Exception as e:
        sys.print_exception(e)
        saveError(e)
      
      # Exponential backoff: 5, 10, 20, 40, 60, 60...
      wait_time = min(60, 5 * (2**(retry_count-1)))
      print(f"Backend call error. Retry in {wait_time} secs ...")
      
      if retry_count > 5: # Reset WiFi after ~5 consecutive failures
        print("Too many failures. Resetting WiFi...")
        nic = network.WLAN(network.STA_IF)
        nic.disconnect()
        nic.active(False)
        time.sleep(1)
        nic.active(True)
        retry_count = 0 
        
      time.sleep(wait_time)
    print("---------------------------")

def setEmergencyrgbUnitColor(setBeepColorIndex, beepColor):
  global rgbUnit
  setBlackColorIndex = setBeepColorIndex-1
  if setBlackColorIndex == -1: setBlackColorIndex = 2
  #print('Colors: ' + str(setBlackColorIndex) + ' ' + str(setBeepColorIndex))
  if rgbUnit != None:
    rgbUnit.set_color(setBlackColorIndex, M5.Display.COLOR.BLACK)
    rgbUnit.set_color(setBeepColorIndex, beepColor)
        
def emergencyMonitor():
  global emergency, response, rgbUnit, beeperExecuted, EMERGENCY_MAX, EMERGENCY_MIN, OLD_DATA_EMERGENCY
  useBeeper = False
  set_colorIndex = 1
  
  while True:
    #print('Emergency monitor checking status')
    if emergency:
      batteryLevel = getBatteryLevel()
      sgv = response[0]['sgv']
      if batteryLevel < 10:
        print('Low battery level ' + str(batteryLevel) + "%!!!")
      elif sgv > EMERGENCY_MAX or sgv <= EMERGENCY_MIN:
        print('Emergency glucose level ' + str(sgv) + '!!!')
      else:
        print('SGV data is older than ' + str(OLD_DATA_EMERGENCY) + ' minutes!!!')  
      
      if rgbUnit != None:
        beepColor = RED
        if sgv > EMERGENCY_MAX: beepColor = ORANGE  
        setEmergencyrgbUnitColor(set_colorIndex, beepColor)
        set_colorIndex += 1
        if set_colorIndex > 2: set_colorIndex = 0 

      if not beeperExecuted:
        useBeeper = checkBeeper()
      if useBeeper:
        M5.Speaker.setVolume(128)
        M5.Speaker.tone(1000, 500)
        M5.Power.setLed(255)
        time.sleep(1)
        M5.Power.setLed(0)
        beeperExecuted = True   
        useBeeper = False 
      else:
        M5.Power.setLed(255)
        time.sleep(1)
        M5.Power.setLed(0)
      print("beeperExecuted=" + str(beeperExecuted) + ", useBeeper=" + str(useBeeper))              
    else:
      #print('No Emergency')
      beeperExecuted = False
      useBeeper = False
      set_colorIndex = 0
      time.sleep(1)

def accelCallback(t):
  global mode, response, config
  acceleration = M5.Imu.getAccel()
  #print("Current acceleration: " + str(acceleration))
  if acceleration[0] > 1.0 and mode == 0: 
    mode = 4 #flip
    if response != None: drawScreen(response[0], noNetwork=lastNoNetwork)
    config["screen-mode"] = mode
    ap.saveConfigFile(config) 
  elif acceleration[0] < -1.0 and mode == 4: 
    mode = 0 #normal 
    if response != None: drawScreen(response[0], noNetwork=lastNoNetwork)
    config["screen-mode"] = mode  
    ap.saveConfigFile(config) 

# --- State Variables ---
was_pressed = False
start_x = 0
start_y = 0
last_x = 0
last_y = 0
touch_handled_emergency = False

def touchPadCallback(t):
    global was_pressed, start_x, start_y, last_x, last_y, SHOW_SECONDS, touch_handled_emergency, emergency, bottomPanelY, lastNoNetwork, firstRun
    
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
            touch_handled_emergency = emergency
            print("Touch Start:", start_x, start_y)
            
        # Continuously update the "last known" position while dragging
        last_x = curr_x
        last_y = curr_y
        if emergency or start_y < bottomPanelY:
            onTouchTap()

    # === STATE 2: RELEASED (Gesture End) ===
    elif count == 0 and was_pressed:
        was_pressed = False
        print("Touch Release at:", last_x, last_y)
        
        # Calculate distance moved
        dx = last_x - start_x
        dy = last_y - start_y
        
        # Determine Gesture
        # 1. Check if movement was significant enough
        if abs(dx) > abs(dy) and abs(dx) > MIN_SWIPE_DIST:
            if dx > 0:
                print(">>> SWIPE RIGHT >>>")
            else:
                print("<<< SWIPE LEFT <<<")
            onTouchSwipe(t)    
        elif abs(dy) > abs(dx) and abs(dy) > MIN_SWIPE_DIST:
            if dy > 0:
                print("vvv SWIPE DOWN vvv")
            else:
                print("^^^ SWIPE UP ^^^")
            onTouchSwipe(t)    
        else:
            if touch_handled_emergency:
               touch_handled_emergency = False
               print("--- TAP (Emergency Silenced) ---")
            elif (last_x < 30 and last_y < 30) or (last_x > SCREEN_WIDTH-30 and last_y > SCREEN_HEIGHT-30):
               SHOW_SECONDS = not SHOW_SECONDS
               print("--- TAP (Show Seconds " + str(SHOW_SECONDS) + ") ---")
            elif start_y >= bottomPanelY and last_y >= bottomPanelY:
               new_bottom = cycleBottomMode()
               print("--- TAP (Bottom Panel -> " + new_bottom + ") ---")
               if not firstRun:
                  drawBottomPanel(useLock=False, noNetwork=lastNoNetwork, forceClear=True)
            else:
               print("--- TAP (No Swipe) ---")
               onTouchTap(saveConfig=True)


def localtimeCallback(t):
  global shuttingDown, mode, secondsDiff, firstRun, bottomPanelDirty, lastNoNetwork
  if not shuttingDown:
    printLocaltime(mode, secondsDiff, silent=True, firstRun=firstRun)
    printBatteryLevel(useLock=False, silent=True)
    if bottomPanelDirty and not firstRun:
      drawBottomPanel(useLock=False, noNetwork=lastNoNetwork, forceClear=True)

def onTouchTap(saveConfig=False):
  global emergency, emergencyPause
  if emergency:
    emergency = False
    emergencyPause = utime.time() + EMERGENCY_PAUSE_INTERVAL
  else:   
    global brightness, config
    brightness += 4
    if brightness > 255: brightness = 1
    M5.Widgets.setBrightness(brightness)
    config["brightness"] = brightness
    print("Setting brightness " + str(brightness))
    if saveConfig:
      ap.saveConfigFile(config)

def onTouchSwipe(t):
  global shuttingDown, mode, config
  config[ap.CONFIG] = 1 if config[ap.CONFIG] == 0 else 0
  ap.saveConfigFile(config)
  WDT(timeout=1000)
  shuttingDown = True
  printCenteredText("Restarting...", mode, backgroundColor=RED, clear=True)  

# main app code -------------------------------------------------------------------     

config = ap.readConfigFile()

M5.begin()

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

printCenteredText("Starting...", mode, backgroundColor=DARKGREY, clear=True)  

envUnit = None

try: 
   i2c0 = I2C(0, scl=Pin(54), sda=Pin(53), freq=40000)
   envUnit = ENVUnit(i2c=i2c0, type=3) 
   tempStr = "%.0f" % envUnit.read_temperature()
   pressureStr = "%.0f" % envUnit.read_pressure()
   humidityStr = "%.0f" % envUnit.read_humidity()
   print('Temperature:', tempStr)
   print('Humidity:', pressureStr)
   print('Pressure:', humidityStr) 
except Exception as e:
   print('Weather Monitoring Unit not found')
   sys.print_exception(e)

if envUnit != None:
   bottomModes = ["weather", "7d", "1d"]
else:
   bottomModes = ["7d", "1d"]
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
     OLD_DATA_EMERGENCY = config["oldDataEmergenc"]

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

# from here code runs only if application is properly configured

try:
  if not connectToWifi():
    printCenteredText("Wifi not connected! Restarting...", mode, backgroundColor=RED, clear=True)
    time.sleep(10)
    machine.reset()

  time_server = 'pool.ntp.org'
  printCenteredText("Setting time...", mode, backgroundColor=DARKGREY) 
  print('Connecting time server ' + time_server)
  now_datetime = None
  while now_datetime is None:
    try:
      print(".", end="")
      #TODO use 0.pool.ntp.org, 1.pool.ntp.org, 2.pool.ntp.org, 3.pool.ntp.org
      ntptime.host = "pool.ntp.org" 
      ntptime.settime()
      now_datetime = getRtcDatetime()
      startTime = utime.time()
    except Exception as e:
      sys.print_exception(e)
      #saveError(e)
      time.sleep(2)
  print("\nCurrent UTC datetime " +  str(now_datetime))

  printCenteredText("Loading data...", mode, backgroundColor=DARKGREY) 

  sgvDict = readSgvFile()
  dictLen = len(sgvDict)
  print("Loaded " + str(dictLen) + " sgv entries")

  stats7d = readStatsFile(STATS_7D_FILE)
  stats1d = readStatsFile(STATS_1D_FILE)
  print("Loaded cached stats (7d=" + str(stats7d != None) + ", 1d=" + str(stats1d != None) + ")")

  localtimeTimer = machine.Timer(2)
  localtimeTimer.init(period=1000, callback=localtimeCallback)

  #main method and threads

  _thread.start_new_thread(emergencyMonitor, ())
  _thread.start_new_thread(backendMonitor, ())
except Exception as e:
  sys.print_exception(e)
  #saveError(e)
  printCenteredText("Fix config!", mode, backgroundColor=RED, clear=True)