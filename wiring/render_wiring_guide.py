from pathlib import Path
from PIL import Image, ImageDraw, ImageFont


ROOT = Path(__file__).resolve().parents[1]
OUT = Path(__file__).resolve().parent
OUT.mkdir(exist_ok=True)
W, H = 1800, 1273  # A4 landscape ratio, rasterized at print quality.
NAVY = "#14263b"
MUTED = "#60758a"
TEAL = "#18a998"
RED = "#e5484d"
BLACK = "#202a35"
BLUE = "#397bd1"
GREEN = "#27a56b"
YELLOW = "#e4b82e"
ORANGE = "#ec8739"
PURPLE = "#8a59c4"
PALE = "#f4f7fa"
WHITE = "#ffffff"
FONT = r"C:\Windows\Fonts\arial.ttf"
FONT_B = r"C:\Windows\Fonts\arialbd.ttf"


def f(size, bold=False):
    return ImageFont.truetype(FONT_B if bold else FONT, size)


def rr(d, box, fill=WHITE, outline="#d1dbe5", radius=20, width=3):
    d.rounded_rectangle(box, radius=radius, fill=fill, outline=outline, width=width)


def label(d, xy, value, size=25, color=NAVY, bold=False, anchor="la"):
    d.text(xy, value, font=f(size, bold), fill=color, anchor=anchor)


def poly(d, pts, color, width=8):
    d.line(pts, fill=color, width=width, joint="curve")
    r = max(4, width // 2)
    for x, y in (pts[0], pts[-1]):
        d.ellipse((x-r, y-r, x+r, y+r), fill=color)


def base_page(title, subtitle, n):
    im = Image.new("RGB", (W, H), "#edf2f7")
    d = ImageDraw.Draw(im)
    rr(d, (25, 25, W-25, H-25), WHITE, "#dce4eb", 28, 2)
    label(d, (70, 57), "CHESS ARM  /  WIRING GUIDE", 21, TEAL, True)
    label(d, (W-70, 57), f"PAGE {n} / 3", 20, MUTED, True, "ra")
    d.line((70, 95, W-70, 95), fill="#dce5ed", width=2)
    label(d, (70, 125), title, 42, NAVY, True)
    label(d, (70, 178), subtitle, 22, MUTED)
    d.line((70, H-75, W-70, H-75), fill="#e0e7ee", width=2)
    label(d, (W//2, H-49), "Verify the pin labels on your exact board before applying power.", 17, MUTED, False, "mm")
    return im, d


def draw_esp32(d, x, y, w=300, h=330, title="GAME CONTROL ESP32"):
    rr(d, (x, y, x+w, y+h), "#19855e", "#0e6544", 24, 5)
    # header pins
    for i in range(14):
        yy = y+37+i*19
        for xx in (x+15, x+w-15):
            d.ellipse((xx-6, yy-6, xx+6, yy+6), fill="#f3ce50", outline="#916d11", width=2)
    rr(d, (x+78, y+88, x+w-78, y+222), "#293846", "#172430", 12, 3)
    label(d, (x+w//2, y+140), "ESP32", 36, WHITE, True, "mm")
    label(d, (x+w//2, y+184), "DEVKIT", 20, "#d7e3eb", True, "mm")
    rr(d, (x+w//2-33, y+15, x+w//2+33, y+48), "#293846", "#15212c", 5, 2)
    label(d, (x+w//2, y+h-30), title, 17, WHITE, True, "mm")


def draw_cam(d, x, y, w=335, h=240):
    rr(d, (x, y, x+w, y+h), "#248957", "#10683f", 19, 5)
    rr(d, (x+25, y+28, x+165, y+152), "#192630", "#0b161f", 8, 4)
    d.ellipse((x+53, y+49, x+143, y+139), fill="#111c27", outline="#9eb0bf", width=5)
    d.ellipse((x+68, y+64, x+128, y+124), fill="#1c5074", outline="#516f86", width=4)
    d.ellipse((x+88, y+84, x+108, y+104), fill="#071019")
    rr(d, (x+193, y+43, x+w-25, y+130), "#293846", "#17242e", 8, 2)
    label(d, (x+258, y+86), "ESP32-CAM", 19, WHITE, True, "mm")
    for i in range(8):
        xx=x+27+i*39
        d.ellipse((xx-5,y+h-31,xx+5,y+h-21),fill="#f0ce58")
    label(d,(x+w//2,y+h-8),"AI THINKER CAMERA MODULE",16,WHITE,True,"ms")


def draw_lcd(d, x, y, w=360, h=170):
    rr(d,(x,y,x+w,y+h),"#a4afb1","#707d80",18,5)
    rr(d,(x+23,y+20,x+w-85,y+h-32),"#294139","#182d27",10,4)
    label(d,(x+(w-85)//2+23,y+int(h*.43)),"CHESS ARM",21,"#a5e69e",True,"mm")
    label(d,(x+(w-85)//2+23,y+int(h*.65)),"YOUR TURN",18,"#a5e69e",False,"mm")
    rr(d,(x+w-72,y+43,x+w-20,y+h-44),"#1c8057","#0f5c3d",6,2)
    label(d,(x+w//2,y+h-9),"16 x 2 LCD + I2C BACKPACK",15,NAVY,True,"ms")


def draw_shifter(d,x,y,w=250,h=95):
    rr(d,(x,y,x+w,y+h),"#2b805b","#155f42",12,3)
    rr(d,(x+w//2-39,y+20,x+w//2+39,y+h-20),"#273741","#15232b",7,2)
    label(d,(x+w//2,y+h//2),"I2C",18,WHITE,True,"mm")
    label(d,(x+28,y+24),"LV",14,WHITE,True,"mm")
    label(d,(x+w-28,y+24),"HV",14,WHITE,True,"mm")


def draw_button(d,x,y,title,color):
    d.ellipse((x+6,y+59,x+112,y+86),fill="#576270")
    rr(d,(x+13,y+34,x+105,y+68),"#3e4b57","#28333c",9,2)
    d.ellipse((x+22,y+8,x+96,y+45),fill=color,outline="#8c3030",width=3)
    for i,part in enumerate(title.split("\n")):
        label(d,(x+59,y+104+i*18),part,13,NAVY,True,"mm")


def draw_power(d,x,y,w=240,h=100,top="REGULATED SUPPLY",bottom="5 V DC"):
    rr(d,(x,y,x+w,y+h),"#e6ebef","#798895",15,3)
    for i in range(5):
        xx=x+30+i*17
        d.line((xx,y+22,xx,y+42),fill="#8a969e",width=3)
    d.ellipse((x+w-42,y+27,x+w-24,y+45),fill="#48a86d")
    label(d,(x+w//2,y+62),top,15,NAVY,True,"mm")
    label(d,(x+w//2,y+84),bottom,15,MUTED,True,"mm")


def draw_capacitor(d,x,y):
    rr(d,(x,y,x+95,y+78),"#fff","#d5dee7",12,2)
    rr(d,(x+27,y+12,x+68,y+63),"#475b69","#243440",12,2)
    d.line((x+38,y+18,x+38,y+58),fill="#90a4b2",width=3)
    d.line((x+41,y+63,x+41,y+76),fill=RED,width=4)
    d.line((x+57,y+63,x+57,y+76),fill=BLACK,width=4)
    label(d,(x+47,y+90),"2200 µF",14,NAVY,True,"mm")


def draw_pca(d,x,y,w=360,h=230):
    rr(d,(x,y,x+w,y+h),"#28764e","#155a39",20,5)
    chip_top=y+int(h*.25)
    chip_bottom=y+int(h*.70)
    rr(d,(x+106,chip_top,x+w-106,chip_bottom),"#263440","#17212a",9,3)
    label(d,(x+w//2,y+int(h*.42)),"PCA9685",23,WHITE,True,"mm")
    label(d,(x+w//2,y+int(h*.57)),"16-CHANNEL PWM",15,"#d2dbe3",True,"mm")
    for i in range(6):
        xx=x+30+i*50
        rr(d,(xx,y+17,xx+36,y+44),"#edca55","#927623",4,1)
        label(d,(xx+18,y+h-24),f"CH{i}",13,WHITE,True,"mm")


def draw_servo(d,x,y,name):
    rr(d,(x,y+15,x+140,y+108),"#283540","#111b23",15,4)
    rr(d,(x+22,y+35,x+119,y+82),"#dde4e9","#89949d",7,3)
    d.line((x+72,y+35,x+72,y+14,x+115,y+14),fill="#ecf0f4",width=7)
    d.ellipse((x+108,y+5,x+122,y+23),fill="#ecf0f4")
    label(d,(x+70,y+133),name,15,NAVY,True,"mm")
    for i,c in enumerate((ORANGE,RED,BLACK)):
        d.line((x+30+i*11,y+89,x+15+i*11,y+118),fill=c,width=4)


pages=[]

# PAGE 1: complete topology
im,d=base_page("Complete system topology","Computer, bridge, camera, LCD/buttons, arm controller, servo driver, and power domains.",1)
# wires first
poly(d,[(355,390),(500,390),(500,360),(580,360)],BLUE,10)
poly(d,[(880,318),(1010,318),(1010,252),(1190,252)],ORANGE,9)
poly(d,[(880,368),(1055,368),(1055,298),(1190,298)],PURPLE,9)
poly(d,[(880,445),(1010,445),(1010,510),(1160,510)],GREEN,8)
poly(d,[(880,484),(1050,484),(1050,547),(1160,547)],YELLOW,8)
poly(d,[(730,530),(730,680)],ORANGE,8)
poly(d,[(780,530),(805,680)],PURPLE,8)
poly(d,[(880,495),(940,495),(940,690),(855,690)],BLACK,7)
poly(d,[(880,515),(905,515),(905,735),(1120,735)],BLACK,7)
poly(d,[(900,800),(1050,800),(1050,815),(1160,815)],GREEN,7)
poly(d,[(900,840),(1080,840),(1080,850),(1160,850)],YELLOW,7)
poly(d,[(1360,686),(1360,715)],RED,9)
poly(d,[(1410,686),(1460,715)],BLACK,7)
# devices
rr(d,(60,255,355,520),"#e9f2ff","#9ab8dc",22,3)
label(d,(207,291),"PC / LAPTOP",22,NAVY,True,"mm")
rr(d,(93,320,322,438),"#263a50","#122235",13,3)
rr(d,(111,338,304,418),"#d6edf4","#8caeba",5,2)
label(d,(207,379),"Chess Arm App",23,NAVY,True,"mm")
label(d,(207,480),"USB · 460800 baud",18,BLUE,True,"mm")
draw_esp32(d,580,235,300,325,"GAME CONTROL")
draw_cam(d,1190,170,375,245)
label(d,(1380,444),"UART · 460800 baud",18,ORANGE,True,"mm")
rr(d,(1135,475,1580,735),"#f1f8ff","#acc2d9",20,3)
draw_lcd(d,1170,493,370,130)
draw_shifter(d,1240,642,230,70)
rr(d,(930,575,1115,680),"#f3f7fa","#cfdae4",12,2)
label(d,(1022,608),"2 BUTTONS",16,NAVY,True,"mm")
label(d,(1022,638),"GPIO32 / GPIO33",14,MUTED,True,"mm")
rr(d,(570,655,915,880),"#eff7ff","#a3c0dc",20,3)
label(d,(742,698),"ARM CONTROLLER",22,NAVY,True,"mm")
label(d,(742,738),"ESP32 DevKit",21,NAVY,True,"mm")
label(d,(742,785),"UART 115200 · GPIO25/26",17,ORANGE,True,"mm")
label(d,(742,824),"I2C GPIO21/22 → PCA9685",17,GREEN,True,"mm")
rr(d,(1160,725,1585,912),"#fff7e9","#e2c58e",20,3)
draw_pca(d,1205,738,340,145)
draw_power(d,1360,934,230,92,"SERVO SUPPLY","6 V DC · separate")
# legend footer section
rr(d,(65,930,975,1120),"#f8fafc","#d5dee7",16,2)
label(d,(520,964),"COLOR KEY",18,NAVY,True,"mm")
for x,y,c,s in [(110,1000,RED,"+5 V / +6 V power"),(430,1000,BLACK,"GND common"),(720,1000,ORANGE,"TX / servo signal"),(110,1060,PURPLE,"RX UART"),(430,1060,GREEN,"SDA"),(720,1060,YELLOW,"SCL")]:
    d.line((x,y,x+75,y),fill=c,width=9)
    label(d,(x+95,y),s,17,NAVY,True,"lm")
label(d,(W//2,1158),"Camera and LCD need stable 5 V. Servo power uses its own 6 V supply; do not mix these power rails.",18,"#a43a30",True,"mm")
pages.append(im)

# PAGE 2: bridge/camera/LCD/buttons
im,d=base_page("Bridge, camera, LCD and buttons","Pin-by-pin detail for the Game Control ESP32 and its connected modules.",2)
# links behind components
poly(d,[(430,360),(650,360),(650,280),(1060,280)],ORANGE,9)
poly(d,[(430,407),(720,407),(720,330),(1060,330)],PURPLE,9)
poly(d,[(760,590),(850,590),(850,450),(1475,450),(1475,435)],RED,7)
poly(d,[(760,620),(880,620),(880,475),(1530,475),(1530,435)],BLACK,6)
draw_esp32(d,120,275,310,340,"GAME CONTROL ESP32")
draw_cam(d,1060,145,440,290)
label(d,(810,250),"CAM TX / GPIO1 → GPIO16 RX2",17,ORANGE,True,"mm")
label(d,(810,302),"CAM RX / GPIO3 ← GPIO17 TX2",17,PURPLE,True,"mm")
label(d,(810,350),"CROSS TX AND RX",15,MUTED,True,"mm")
rr(d,(895,535,1570,1055),"#f4f8fc","#b6c6d6",20,3)
label(d,(1230,570),"16×2 LCD + BUTTON PANEL",22,NAVY,True,"mm")
draw_lcd(d,925,590,335,150)
draw_button(d,1275,610,"PLAY/STOP\nGPIO33",BLUE)
draw_button(d,1410,610,"REFRESH/CHECK\nGPIO32",RED)
label(d,(1052,790),"I2C LEVEL SHIFTER",15,NAVY,True,"mm")
draw_shifter(d,935,805,235,90)
draw_power(d,1265,810,250,90,"PANEL SUPPLY","regulated 5 V")
label(d,(1230,940),"LV = 3.3 V from ESP32  ·  HV = 5 V",16,GREEN,True,"mm")
label(d,(1230,976),"SDA GPIO21 → LV1 ; HV1 → LCD SDA",16,GREEN,True,"mm")
label(d,(1230,1012),"SCL GPIO22 → LV2 ; HV2 → LCD SCL",16,YELLOW,True,"mm")
label(d,(1230,1042),"LCD GND and 5 V supply GND are common",15,NAVY,True,"mm")
draw_power(d,510,565,250,95,"CAMERA SUPPLY","regulated 5 V")
label(d,(635,680),"5 V → ESP-CAM 5V input; GND shared",14,RED,True,"mm")
# connection table
rr(d,(65,690,830,1075),"#ffffff","#d1dbe5",18,3)
label(d,(445,730),"CONNECTION CHECKLIST",20,NAVY,True,"mm")
rows=[
 ("PC USB", "Game Control USB port", BLUE),
 ("ESP-CAM GPIO1 / U0T TX", "Game Control GPIO16 / RX2", ORANGE),
 ("ESP-CAM GPIO3 / U0R RX", "Game Control GPIO17 / TX2", PURPLE),
 ("ESP-CAM GND", "Game Control GND", BLACK),
 ("LCD SDA / SCL", "GPIO21/22 through I2C level shifter", GREEN),
 ("Left button", "GPIO33 → switch → GND", BLUE),
 ("Right red button", "GPIO32 → switch → GND", RED),
 ("Camera power", "stable regulated 5 V; share GND", RED),
]
yy=772
for left,right,c in rows:
    d.line((100,yy+14,152,yy+14),fill=c,width=8)
    label(d,(170,yy),left,15,NAVY,True)
    label(d,(800,yy),right,15,NAVY,False,"ra")
    yy+=38
label(d,(100,1083),"Use the button's two switch contacts only. ESP32 internal pull-up is enabled.",15,"#a43a30",True)
label(d,(1215,1100),"Use a bidirectional level shifter; do not expose ESP32 I2C pins to 5 V pull-ups.",16,"#a43a30",True,"mm")
pages.append(im)

# PAGE 3: arm and servo power
im,d=base_page("Arm controller, PCA9685 and servo power","UART links the two ESP32 boards. The PCA9685 drives six servos from a separate supply.",3)
draw_esp32(d,75,305,290,320,"GAME CONTROL")
rr(d,(430,265,900,545),"#eff6ff","#a8bfd8",20,3)
label(d,(665,308),"UART · 115200 BAUD",24,NAVY,True,"mm")
label(d,(665,373),"GPIO25 TX  →  GPIO16 RX",21,ORANGE,True,"mm")
label(d,(665,427),"GPIO26 RX  ←  GPIO17 TX",21,PURPLE,True,"mm")
label(d,(665,490),"GND  ↔  GND",20,BLACK,True,"mm")
poly(d,[(365,390),(430,390)],ORANGE,9)
poly(d,[(365,440),(430,440)],PURPLE,9)
poly(d,[(365,490),(430,490)],BLACK,7)
poly(d,[(1215,295),(1270,295),(1270,300),(1320,300)],RED,7)
rr(d,(955,260,1215,555),"#edf7ef","#96c29f",20,3)
label(d,(1085,300),"ARM ESP32",23,NAVY,True,"mm")
rr(d,(1000,330,1170,440),"#237a58","#155338",12,3)
label(d,(1085,385),"DEVKIT",21,WHITE,True,"mm")
label(d,(1085,480),"Board power: USB / regulated 5 V",15,NAVY,True,"mm")
label(d,(1085,515),"3V3 → PCA VCC · common GND",14,GREEN,True,"mm")
draw_pca(d,1320,245,390,245)
poly(d,[(1215,375),(1270,375),(1270,340),(1320,340)],GREEN,8)
poly(d,[(1215,425),(1290,425),(1290,385),(1320,385)],YELLOW,8)
poly(d,[(1215,475),(1300,475),(1300,435),(1320,435)],BLACK,7)
label(d,(1260,310),"GPIO21 SDA",15,GREEN,True,"mm")
label(d,(1290,405),"GPIO22 SCL",15,YELLOW,True,"mm")
label(d,(1270,276),"3V3 → VCC",14,RED,True,"mm")
rr(d,(1300,535,1715,665),"#fff6e8","#e2bd7d",18,3)
draw_power(d,1315,550,235,90,"SERVO POWER","regulated 6 V · 5 A+")
draw_capacitor(d,1595,545)
poly(d,[(1450,490),(1450,535)],RED,9)
poly(d,[(1510,490),(1580,535)],BLACK,7)
label(d,(1510,685),"6 V supply + → PCA V+   ·   GND → PCA GND",15,NAVY,True,"mm")
# Individual servo illustrations with explicit channel mapping.
rr(d,(75,720,1725,1020),"#f8fafc","#d4dee7",18,3)
label(d,(900,755),"PCA OUTPUT CHANNELS → SERVO SIGNAL INPUTS",18,NAVY,True,"mm")
for x,name in [(145,"CH0 · BASE"),(405,"CH1 · SHOULDER"),(665,"CH2 · ELBOW"),(925,"CH3 · WRIST ROT."),(1185,"CH4 · WRIST TILT"),(1445,"CH5 · GRIPPER")]:
    draw_servo(d,x,790,name)
label(d,(900,974),"Connect each servo's signal, V+, and GND plug to its matching PCA channel; follow the labels on the module.",16,MUTED,True,"mm")
rr(d,(75,1040,1725,1155),"#f7fafc","#d5dee7",18,2)
label(d,(900,1067),"POWER RULES",18,NAVY,True,"mm")
label(d,(110,1112),"ESP32 3V3 → PCA VCC",17,GREEN,True)
label(d,(490,1112),"Separate 6 V + → PCA V+",17,RED,True)
label(d,(870,1112),"All grounds common",17,BLACK,True)
label(d,(1230,1112),"2200 µF: + to V+ / − to GND",17,NAVY,True)
label(d,(900,1182),"Never power servos from USB or ESP32 5 V. Never connect 6 V to PCA VCC or ESP32 3V3.",17,"#a43a30",True,"mm")
pages.append(im)

# Save individual raster pages and a single multi-page PDF.
pngs=[]
page_names = [
    "01-system-overview.png",
    "02-bridge-camera-lcd-buttons.png",
    "03-arm-pca9685-servos.png",
]
for name, im in zip(page_names, pages):
    path=OUT/name
    im.save(path,optimize=True)
    pngs.append(path)
pages[0].save(
    OUT/"Chess-Arm-Wiring.pdf",
    save_all=True,
    append_images=pages[1:],
    resolution=150.0,
    title="Chess Arm Wiring Guide",
    author="Chess Arm",
    subject="ESP32 bridge, camera, LCD, buttons, arm controller, PCA9685, and servo wiring",
)
print("Created:")
for path in [OUT/"Chess-Arm-Wiring.pdf", *pngs]:
    print(path)
