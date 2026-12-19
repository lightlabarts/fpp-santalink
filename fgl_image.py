"""Pure artwork encoder. Returns bytes only; no ports, files, sockets or USB.

BOCA FGL46 rev16.7, p41: positioned 1-bit BMP byte-count download, then p41's
print command. Firmware, dimensions, DPI and presenter must be bench-qualified.
Do not treat an encoded file or USB write as a presented/taken ticket.
"""
import struct
MAX_DOTS=2400

def bitmap_to_bmp(width,height,packed_rows):
    """Input: top-down, MSB-first, PBM-style 1=black packed rows (no header)."""
    if type(width) is not int or type(height) is not int or not 1<=width<=MAX_DOTS or not 1<=height<=MAX_DOTS:
        raise ValueError('Unsupported bounded bitmap dimensions')
    rowbytes=(width+7)//8
    if not isinstance(packed_rows,bytes) or len(packed_rows)!=rowbytes*height:
        raise ValueError('Bitmap byte count does not match dimensions')
    stride=((width+31)//32)*4
    rows=[]
    for y in range(height-1,-1,-1):
        row=bytearray(packed_rows[y*rowbytes:(y+1)*rowbytes])
        if width%8:row[-1]&=(0xff<<(8-width%8))&0xff
        rows.append(bytes(row)+bytes(stride-rowbytes))
    pixels=b''.join(rows);offset=14+40+8
    header=struct.pack('<2sIHHI',b'BM',offset+len(pixels),0,0,offset)
    dib=struct.pack('<IiiHHIIiiII',40,width,height,1,1,0,len(pixels),0,0,2,2)
    palette=b'\xff\xff\xff\x00\x00\x00\x00\x00' # PBM zero white, one black
    return header+dib+palette+pixels

def encode_ticket(width,height,packed_rows,*,dpi,stock_width_mm,stock_length_mm):
    if dpi not in (200,203,300):raise ValueError('Require a qualified 200, 203 or 300 dpi profile')
    if not 50.8<=stock_width_mm<=82.5 or not 40<=stock_length_mm<=300:
        raise ValueError('Stock profile is outside supported candidate bounds')
    if width>int(stock_width_mm*dpi/25.4) or height>int(stock_length_mm*dpi/25.4):
        raise ValueError('Artwork exceeds the configured stock profile')
    bmp=bitmap_to_bmp(width,height,packed_rows)
    return b'<SP0,0><bmp><G'+str(len(bmp)).encode('ascii')+b'>'+bmp+b'<p>'
