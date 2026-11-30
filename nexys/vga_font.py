import re

INPUT_FILE = "font8x8_basic.h"
OUTPUT_FILE = "font8x8.hex"

with open(INPUT_FILE, "r", encoding="utf-8") as f:
    content = f.read()

# Extract only the array body inside { ... };
match = re.search(r"font8x8_basic\s*\[\s*\d*\s*\]\s*\[\s*8\s*\]\s*=\s*\{(.*?)\};", content, re.DOTALL)
if not match:
    raise ValueError("Could not find font8x8_basic array in header file.")

array_body = match.group(1)

# Strip C-style comments so hex values inside comments aren't captured
array_body = re.sub(r"//.*", "", array_body)
array_body = re.sub(r"/\*.*?\*/", "", array_body, flags=re.DOTALL)

# Find all 0xXX hex bytes
hex_bytes = re.findall(r"0[xX]([0-9a-fA-F]{2})", array_body)

if len(hex_bytes) != 128 * 8:
    print(f"Warning: Expected 1024 bytes, found {len(hex_bytes)} bytes.")

# Write 8 bytes (one 8x8 character) per line in uppercase hex
with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
    for i in range(0, len(hex_bytes), 8):
        row = " ".join(b.upper() for b in hex_bytes[i:i+8])
        f.write(row + "\n")

print(f"Successfully wrote {len(hex_bytes)} bytes ({len(hex_bytes)//8} characters) to {OUTPUT_FILE}")
