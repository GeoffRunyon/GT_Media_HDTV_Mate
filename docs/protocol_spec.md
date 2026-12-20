# Protocol Specification: GTMEDIA HD TV Mate (`23E2:2B02`)

*Drafted from live Phase 1 USB descriptor capture ([usb_descriptors.txt](./usb_descriptors.txt)) and static inspection of [ref/cxd28xx](https://github.com/koreapyj/cxd28xx) (`it930x.c`, `cxd2878.c`, `cxd2878.h`, `cxd2878_priv.h`, `alp.c`, `utils/extract_firmware_hdtvmate.c`).*

> **Verification Status (2026-12-19 — Phases 1–3 LIVE-VERIFIED):** USB descriptors/strings (`'Zenview'`, `'HDTV Mate'`, `'AF0102023700001'`), IT930x bulk framing/checksums, `REG_READ 0x1222..0x1224 = 01 06 93` (IT930x/IT9306 rev `0x01`), firmware scatter load & boot (`dvb-usb-hdtvmate.fw` → **`1.12.0.0`**), post-boot GPIOs/I2C relay, **CXD2878/CXD6801 (`0x396`)** init, **ASCOT3I (`0x7F = 0xE1`)** init, **ATSC 1.0 tuning/lock/`EP4 IN` streaming** (RF 31, `25.0 dB` SNR, `19.42 Mbps`, `0` TEI/`0` CC errors, `WHRO-HD` TVCT decoded), and **ATSC 3.0 tuning/lock/`ALP-div-TS` → A/330 ALP → IPv4/UDP/LLS** (RF 14, PLP 0, `SLT` + `CDT` + `LMT` decoded) are **all live-verified** on the attached unit via `WinUSB.sys`. *Discovered FW/stream quirks:* (1) bare `GENERIC_I2C_RD` returns stale bytes with `result = 0x00` on NACK (use `0xF424` repeated-start, which returns `result = 0x15`); (2) after `flush_ts_fifo()`, `ALP-div-TS` `0x47` packets can start at an arbitrary byte offset (`+32`/`+160`), so consumers must resync on 3×`0x47` @ 188-byte stride.

---

## 1. Hardware Architecture & Board Config

From `ref/cxd28xx/it930x.c` lines 2710–2724 (`Zenview HDTV Mate`, `23e2:2b02`):

| Component | Part / Setting | Notes |
| :--- | :--- | :--- |
| USB Bridge | **ITE IT930x** (IT9303 family) | High-Speed USB 2.0, `bInterfaceClass = 0xFF`, 4 bulk EPs |
| Demodulator | **Sony CXD2878** (or SiP `CXD6801`/`CXD6802`) | Verified via `SLV-X` bank `0x00`, regs `0xFB`/`0xFD` |
| Tuner | **Sony ASCOT3** (internal SiP tuner) | Behind `SLV-X` I2C repeater; supports `FREIA` on `CXD6822`/`CXD2878A` |
| Secure Element | **Microchip ATECC608** | Reported at 8-bit I2C `0xC8` (7-bit `0x64`) on bus 3 (not used for unencrypted tuning) |
| Firmware | `dvb-usb-hdtvmate.fw` | Extracted from `liba3_phy_sony.so` symbol `brFirmware_codes` (`dvb-usb-it9303-01.fw` also works with slightly worse ATSC 3.0 perf) |
| Demod XTAL | `24 MHz` (`SONY_DEMOD_XTAL_24000KHz = 1`) | Written to `SLV-X` bank `0x00`, reg `0x14` |
| Tuner XTAL | `24 MHz` (`SONY_ASCOT3_XTAL_24000KHz = 2`) | `REF_R = 0x03`, `x_pon` reg `0x81 = 0x18` |
| TS Port | Port `0` | Serial mode (`ts_mode = 0`, `ts_ser_data = 0`), continuous clock (`ts_clk = 1`), `ts_clk_mask = 1` |
| I2C Bus | Bus `3` | `i2c_notify = 0x38` written to bridge reg `0x4975`; `0x4971 = 0x03` |
| GPIOs | `GPIO2` (reset pulse), `GPIO11` (HIGH = I2C bus enable), `GPIO14` (HIGH = power rail) | `gpio_power = 0`, `gpio_lnb = 0`, `gpio_sc_reset = 0` |
| ATSC 3.0 Output | `SONY_DEMOD_OUTPUT_ATSC3_ALP_DIV_TS` (`1`) | ALP encapsulated into 188-byte MPEG-TS packets with 3-byte header |

### I2C Slave Address Map (IT930x Bus 3)

| Logical Slave | 7-bit Addr | 8-bit Addr (Wire) | Purpose |
| :--- | :--- | :--- | :--- |
| `SLV-T` | `0x6C` | `0xD8` | Sony demodulator main/terrestrial/ATSC 3.0 banks |
| `SLV-X` | `0x6E` | `0xDC` (`addr_slvt + 2`) | Sony demodulator system, chip ID, XTAL, I2C repeater |
| `SLV-R` | `0x4C` | `0x98` (`addr_slvt - 0x20`) | ATSC 1.0 RISC/MCU command mailbox |
| `SLV-M` | `0x18` | `0x30` (`addr_slvt - 0x54`) | ATSC 1.0 lock/SNR/status monitor |
| Tuner (ASCOT3) | `0x60` | `0xC0` | Internal RF tuner (requires `SLV-X` repeater enabled) |
| ATECC608 (reported) | `0x64` | `0xC8` | Secure element (do not write) |

---

## 2. USB Endpoints & Framing (IT930x)

| Endpoint | Direction | Type | MPS | Role |
| :--- | :--- | :--- | :--- | :--- |
| `0x02` (`EP2 OUT`) | Host → Device | Bulk | 512 | Command frames |
| `0x81` (`EP1 IN`) | Device → Host | Bulk | 512 | Command response frames |
| `0x84` (`EP4 IN`) | Device → Host | Bulk | 512 | MPEG-TS / ALP-div-TS stream |
| `0x85` (`EP5 IN`) | Device → Host | Bulk | 512 | Secondary stream endpoint (unused on single-frontend HDTV Mate) |

### Command Frame Format (`EP2 OUT`)
Max payload: `250` bytes. Max packet: `512` bytes. Default USB timeout: `1000 ms`.

```text
Byte 0        : frame_len = total_bytes - 1   (i.e. 3 + payload_len + 2)
Byte 1        : cmd_hi  (command ID MSB)
Byte 2        : cmd_lo  (command ID LSB)
Byte 3        : seq     (8-bit incrementing sequence number)
Byte 4..4+N-1 : payload (N bytes, 0..250)
Byte 4+N..5+N : checksum (16-bit big-endian, ones-complement of big-endian 16-bit word sum over bytes [1 .. 4+N-1])
```

### Response Frame Format (`EP1 IN`)
Minimum length: `5` bytes.

```text
Byte 0        : rx_len - 1
Byte 1        : seq echo
Byte 2        : result (0x00 = OK; nonzero = error)
Byte 3..L-3   : response payload (if any)
Byte L-2..L-1 : checksum (16-bit big-endian, over bytes [1 .. L-3])
```

### Checksum Algorithm
```python
def it930x_checksum(buf: bytes) -> int:
    total = 0
    for i in range(0, len(buf) - 1, 2):
        total += (buf[i] << 8) | buf[i + 1]
    if len(buf) & 1:
        total += buf[-1] << 8
    return (~total) & 0xFFFF
```
Note: `sum` is accumulated as a 32-bit unsigned integer in `it930x.c` and truncated by `(u16)~sum` (standard 16-bit inverted sum, no end-around carry folding).

### Command IDs

| Command ID | Name | TX Payload | RX Payload |
| :--- | :--- | :--- | :--- |
| `0x0000` | `REG_READ` | `[len, proc=0x02, addr32_be]` | `len` bytes |
| `0x0001` | `REG_WRITE` | `[len, proc=0x02, addr32_be, data...]` | none |
| `0x0022` | `QUERYINFO` | `[0x01]` | 4-byte FW version (`big-endian`, `0` = cold boot) |
| `0x0023` | `BOOT` | none | none |
| `0x0029` | `FW_SCATTER_WRITE` | raw firmware block (`<= 250` bytes) | none |
| `0x002A` | `GENERIC_I2C_RD` | `[len, bus, addr8]` | `len` bytes |
| `0x002B` | `GENERIC_I2C_WR` | `[len, bus, addr8, data...]` | none |
| `0x0033`–`0x0035` | `UART_READ`/`WRITE`/`CTRL` | Smartcard UART (unused on HDTV Mate) | — |

---

## 3. IT930x Bridge Registers & GPIO Map

### Key Registers
| Address | Name | Purpose / Init Value |
| :--- | :--- | :--- |
| `0x4900` | `I2C_TRIG` | Long I2C relay trigger: `[0xF4=WR/0xF5=RD, bus, addr8, len]` |
| `0x4963`–`0x4971` | `I2C_BUS_REGS` | Frontend 0..4 I2C bus regs (`fe0 = 0x4971 -> 0x03`) |
| `0x4964`–`0x4975` | `I2C_ADDR_REGS` | Frontend 0..4 notify addr regs (`fe0 = 0x4975 -> 0x38` on HDTV Mate) |
| `0x4976` | `CLK_DISABLE` | `0x00` pre-init, `0x01` post-boot |
| `0x4977` | `EXT_CLK_RESET` | `0x00` |
| `0x4978` | `TS_CLK_CFG` | `0x00` |
| `0x4BFB` | `PLL_RESET` | `0x00` |
| `0xD830`–`0xD833` | `TS_OUT_CFG0..2`, `TS_OUT_EN` | `0x00, 0x01, 0x00`, enable `0x01` |
| `0xDA05`, `0xDA06` | Clock/TS save-restore | `0xDA05 = 0x01` pre-init; `0xDA05 = 0x00`, `0xDA06 = 0x00` post-boot |
| `0xDA10`, `0xDA1D` | Bridge TS config / enable pass | `0xDA10 = 0x00`; toggle `0xDA1D: 0x01 -> 0x00` around `0xDD11` |
| `0xDA1A` | `TS_SYNC_BYPASS` | `0x00` |
| `0xDA34`, `0xDA51`, `0xDA5F..62` | TS tag | `0x00, 0xBC, 0x00, 0x00, 0x00, 0x00` |
| `0xDA4C + port` | TS port enable | `0x01` (port 0 = `0xDA4C`) |
| `0xDA58 + port` | Serial mode (ports 0–1) | `0x00` (port 0 = `0xDA58`) |
| `0xDA5A` | `TS_FAIL_IGNORE` | `0x1F` (ignore all 5 port failures) |
| `0xDA73 + port`, `0xDA78 + port` | Aggre mode / sync byte | Single-FE: `0x01`, `0x47` |
| `0xDD0C`, `0xDD11`, `0xDD13`, `0xDD88..89` | USB TS transfer threshold & clk | `0xDD88 = (URB_BUF_SIZE // 4)` LE16 (`188 * 348 / 4 = 16356 = 0x3FE4`); `0xDD0C = 0x80`; toggle bit 5 of `0xDD11` low→`0xDD13=0`→high |
| `0xF000` | `I2C_READ_BUF` | Staged I2C read buffer (`len > 40`) |
| `0xF001` | `I2C_WRITE_BUF` | Staged I2C write buffer (`len > 40`, written in 40-byte chunks) |
| `0xF103` | `I2C_BUS1_SPEED` | `0x07` |
| `0xF41A`, `0xF41F` | Bridge I2C/TS pin cfg | `0xF41A = 0x01`; `0xF41F |= 0x04` |
| `0xF424` | `I2C_BUS_CTRL` | `0x01` = suppress STOP (repeated-start), `0x00` = normal STOP |
| `0xF6A7` | `I2C_BUS0_SPEED` | `0x07` |

### GPIO Registers Used by HDTV Mate
Each GPIO has `en` (1=output), `on` (1=enable), `val` (output value; input is `val - 1`):
* **GPIO 2 (demod reset, active-low pulse):** `en = 0xD8B8`, `on = 0xD8B9`, `val = 0xD8B7`
* **GPIO 11 (I2C bus enable, set HIGH post-boot):** `en = 0xD8D4`, `on = 0xD8D5`, `val = 0xD8D3`
* **GPIO 14 (power rail, set HIGH pre-init):** `en = 0xD8E4`, `on = 0xD8E5`, `val = 0xD8E3`

---

## 4. Initialization Sequence

1. **Bridge Pre-Init (`it930x_stage_pre_init`):**
   * Write `0xDA05 = 0x01`.
   * Pulse `GPIO2` (`val=1, en=1, on=1, val=0, val=1`).
   * Set `GPIO14 = 1`.
   * Write `0x4976=0x00`, `0x4BFB=0x00`, `0x4978=0x00`, `0x4977=0x00`, `0xF6A7=0x07`, `0xF103=0x07`, `0xDA1A=0x00`.
2. **Firmware Ready Check (`it930x_stage_fw_ready`):**
   * Call `QUERYINFO(0x01)` → 4-byte `fw_version`.
   * If `fw_version == 0` (cold boot), parse `dvb-usb-hdtvmate.fw` into scatter blocks:
     * Each block starts with `0x03`, `seg_cnt = p[3]`, header size `4 + seg_cnt * 3`.
     * Total data bytes `block_len = sum(p[6 + j*3] for j in range(seg_cnt))`.
     * If `block_len == 0`, skip header; else send `FW_SCATTER_WRITE` (`0x0029`) with `header + data` (`<= 250` bytes).
     * Send `BOOT` (`0x0023`), then re-read `QUERYINFO(0x01)` and confirm `fw_version != 0`.
3. **Bridge Post-Boot (`it930x_stage_post_boot`):**
   * Re-write `0xF6A7=0x07`, `0xF103=0x07`, `0xDA1A=0x00`.
   * Patch `0xF41F |= 0x04`; write `0xDA10=0x00`, `0xF41A=0x01`, `0xDA1D=0x01`.
   * Toggle bit `5` of `0xDD11`: clear `0x20`, write `0xDD13=0x00`, set `0x20`.
   * Write `0xDD88..89 = (URB_BUF_SIZE // 4)` LE16, `0xDD0C=0x80`, `0xDA05=0x00`, `0xDA06=0x00`, `0xDA1D=0x00`.
   * Write `0xD920=0x00`, `0xD833=0x01`, `0xD830=0x00`, `0xD831=0x01`, `0xD832=0x00`.
   * Write `0x4976=0x01`, `0x4975=0x38`, `0x4971=0x03`.
   * Set `GPIO11 = 1` (I2C bus enable).
   * Pulse `GPIO2` (demod reset).
   * Write `0xDA5A = 0x1F`.
4. **Sony Demodulator Detection & Init (`cxd2878_attach` + `cxd2878_init`):**
   * `SLV-X` (`0x6E`): write `0x00=0x00`, read `0xFB` (`d0`) and `0xFD` (`d1`).
   * `chip_id = ((d0 & 0x03) << 8) | d1`:
     * `0x090`: CXD2856/CXD6800, `0x091`: CXD2857, `0x396`: **CXD2878/CXD6801**, `0x297`: CXD2879, `0x197`: CXD6802, `0x19C`: CXD6822, `0x39A`: CXD2878A.
   * For ASCOT3/FREIA: `SLV-X` `0x02=0x00`, wait `4 ms`, `0x00=0x00`, `0x1D=0x00`, `0x14=0x01` (24 MHz XTAL), wait `1 ms`, `0x50=0x00`, `0x10=0x00` (negate XSRST), wait `21 ms`.
   * Write `SLV-X` `0x00:0x1A = 0x01`, wait `2 ms`.
   * Enable I2C repeater (`SLV-X` `0x08 = 0x01`, wait `20 ms`), run `ascot3_init()` (detect `0x7F`, write `0x99..0x9A`, `0x81..0x94`, `0x9B`, wait `10 ms`, check `0x1A == 0`, VCO current `0x95`, ASCOT3I regs `0xB0/0x30/0xB1/0xB3/0xB4`, standby `0x67/0x74/0x5E..60/0x88/0x87/0x80`), disable repeater (`0x08 = 0x00`, wait `20 ms`).
   * Configure serial TS output on `SLV-T` (`0x6C`): `0x00:0xC4` bit 7=`0x80` (serial), bit 3=`0x00` (`TSDATA0`), bit 4=`0x00`; `0x02:0xE4` bit 0=`0x00`; `0x00:0xC6` and `0x60:0x52` = `ts_clk_mask` (`0x01`); drive strength 4 mA (`0x00:0x95`, `0x96`, `0x97`).

---

## 5. I2C Tunneling Format

All demodulator and tuner accesses use **IT930x Bus `3`** with **8-bit slave address** (`addr7 << 1`):
* **Write (`len <= 40`):** `GENERIC_I2C_WR` (`0x002B`) with `[len, bus, addr8, data...]`.
* **Write (`40 < len <= 255`):** Write `data` in 40-byte chunks to `0xF001 + off`, then write `[0xF4, bus, addr8, len]` to `0x4900`.
* **Read (`len <= 40`):** `GENERIC_I2C_RD` (`0x002A`) with `[len, bus, addr8]`.
* **Read (`40 < len <= 255`):** Write `[0xF5, bus, addr8, len]` to `0x4900`, then `REG_READ` from `0xF000`.
* **Repeated-Start Register Read (`wr` then `rd`):**
  1. Write `0xF424 = 0x01` (suppress STOP).
  2. Write `[reg]` to `addr8`.
  3. Write `0xF424 = 0x00` (release bus).
  4. Read `len` bytes from `addr8`.
* **Tuner Access:** Wrap I2C transfers to `0x60` (`0xC0`) with `SLV-X` (`0x6E`) reg `0x08 = 0x01` (+20 ms) before and `0x08 = 0x00` (+20 ms) after.

---

## 6. Tuning Sequences (6 MHz North America)

### Common Step: `ascot3_tune(freq_khz)`
Uses `g_param_table_ascot3i`:
* **ATSC 1.0 (8-VSB):** `IF=3.7 MHz`, `OUTLMT=0`, `RF_GAIN=AUTO (0x80)`, `IF_BPF_GC=0x08`, `RFOVLD=(0x0B,0x0B,0x0B)`, `IFOVLD=(0x03,0x03,0x03)`, `BW=0`, `FIF_OFFSET=OFFSET(-6)=0x1A`, `BW_OFFSET=OFFSET(-3)=0x1D`, `IS_LOWERLOCAL=0`.
* **ATSC 3.0 (6 MHz):** `IF=3.6 MHz`, `OUTLMT=0`, `RF_GAIN=AUTO (0x80)`, `IF_BPF_GC=0x08`, `RFOVLD=(0x0B,0x0B,0x0B)`, `IFOVLD=(0x02,0x02,0x02)`, `BW=0`, `FIF_OFFSET=OFFSET(-8)=0x18`, `BW_OFFSET=OFFSET(-3)=0x1D`, `IS_LOWERLOCAL=0`.
* Write `0x74` bits `[1:0]=0x02`, `0x87..88={0xC4,0x40}`, `0x91..92={0x10,0x20}`, `0x9C..9D={0x00,0x00}`, `0x5E..66={0xEE,0x02,0x1E,0x67,0x03(24MHz),0xB4,0x78,0x08,0x30}`, clear `0x67` bits `[2:1]`, write `0x68..0x78` (with 20-bit LE `freq_khz` at `0x70..0x72`, `0x73=0xFF`, `0x74=0x11`, `0x75..78={0x99,0x00,0x24,0x87}`), wait `50 ms`, write `0x88=0x00`, `0x87=0xC0`, wait `10 ms`.

### ATSC 1.0 (`SYS_ATSC`, 8-VSB, 6 MHz)
1. Sleep previous active mode if switching (`cxd2878_sleep`).
2. `SLtoAA`: configure TS clock (`setTSClkModeAndFreq`), `SLV-X 0x00:0x17=0x0F`, `SLV-T 0x00: {0xA9=0x00, 0x2C=0x01, 0x4B=0x74, 0x49=0x00}`, `SLV-X 0x18=0x00`, `SLV-R 0x00=0x01`, `SLV-R 0x48=0x01`.
3. Write `SLV-R` indirect mailbox (`0x0A`, cmd `0xC5`): IF freq (`round((3.7/24.0)*2^32)` LE32) to `0xA3:0xA1..A4`, init params to `0xA0:0x13`, `0x06:0xA0..AD`, signal thresholds `0x7FFB61` / `0x7C4926`, `0x06:0x71`, `0xA3:0xA0`; clear `SLV-T 0x00:0x80` HiZ bits & `0x81`.
4. Tune ASCOT3 to `freq_hz // 1000` kHz.
5. Issue `SLV-R` soft-reset mailbox (`cmd 0xB3, arg 0x10` for 8-VSB), then enable TS output (`SLV-T 0x00:0xC3 = 0x00`).

### ATSC 3.0 (`SYS_ATSC3`, 6 MHz, `ALP_DIV_TS`)
1. Program spectrum inversion (`SLV-T 0x90:0xF3=0x00`), CCI/CW filter (`0x98:0xC6=0x04`, `0x9B:0x11=0x20`, `0x9A:0x3C..43`, `0x9A:0x50=0x05`).
2. Program PLP filter (`SLV-T 0x93`):
   * Single PLP `p` (0–63): `0x85 = 0x00`, `0x80..83 = [0x80 | p, 0, 0, 0]`.
   * Auto / all PLPs: `0x85 = 0x01`, `0x80..83 = [0x80, 0, 0, 0]`.
   * Trigger update: `0x9C = 0x01`.
3. `SLtoAA3`: configure TS clock (`setTSClkModeAndFreq` with `tsClkManualOn=1, tsRateCtrlOff=0, tsInOff=1`, `0x95:0x11=0x5C`, `0x02:0xE7=0x01`), `SLV-X 0x00:0x17=0x0E`, `SLV-T 0x00: {0xA9=0x00, 0x2C=0x01, 0x4B=0x74, 0x49=0x00}`, `SLV-X 0x18=0x00`, `SLV-T 0x11: {0x6A=0x50, 0x33..35={0x00,0x03,0x3B}}`, `SLV-T 0x95:0x23=0x03`, `SLtoAA3_BandSetting(6 MHz)` (`configATSC3_6 = round((3.6/48.0)*2^24)`), un-HiZ pins.
4. Tune ASCOT3 to `freq_hz // 1000` kHz.
5. `tuneEnd`: `SLV-T 0x00:0xFE=0x01`, enable TS output (`SLV-T 0x00:0xC3=0x00`).

---

## 7. Streaming Control, Lock Status & Signal Metrics

### Start Streaming (`EP4 IN`)
1. Write `0xDA1A = 0x00`.
2. Configure TS port 0 (`it930x_stage_ts_port_cfg`):
   * `0xDA34=0x00`, `0xDA51=0xBC`, `0xDA5F..62=0x00`.
   * `0xDA58=0x00` (serial), `0xDA73=0x01` (sync-byte aggre), `0xDA78=0x47`, `0xDA4C=0x01` (enable port 0), `0xDA5A=0x1F`.
3. Flush stale FIFO with one short bulk read from `0x84` (100 ms timeout).
4. Read bulk packets from `0x84` in multiples of `188` bytes (driver uses 8 async URBs × `188 * 348 = 65424` bytes).

### Hardware 64-Entry PID Filter (Live-Verified on Port 0, IT930x/IT9306 FW `1.12.0.0`)
Verified live on RF 31 (`15.4 Create`, PIDs `{0x0000, 0x0050, 0x0051, 0x0054, 0x1FFB}`): dropped stream rate from `19.01 Mbps` (`28` PIDs) to `2.72 Mbps` (`5` PIDs, **6.98× reduction**), `0` TEI, `0` sync misses; simultaneous multi-client fan-out (`15.1` + `15.4`) passed exact union `[0, 48, 49, 52, 80, 81, 84, 8187]` with `0` dropped chunks.
* **Port 0 index/mode registers:** `pid_index = 0xDA15`, `map_index = 0xDA11`, `remap_mode = 0xDA13`, `aggre_mode = 0xDA73`.
* **Entry staging registers:** `PID_INDEX_EN = 0xDA14`, `PID_DAT_L = 0xDA16`, `PID_DAT_H = 0xDA17`, `PID_OFFSET_L = 0xDA81`, `PID_OFFSET_H = 0xDA82`.
* **Reset:** For `idx = 0..63`, write `0xDA14=0x00`, `0xDA17=0x1F`, `0xDA16=0xFF`, `0xDA15=idx`.
* **Add PID:** Write `0xDA17=hi`, `0xDA16=lo`, `0xDA14=0x01`, `0xDA15=idx`, then repeat `hi`/`lo` and write `0xDA11=idx`.
* **Enable / Disable:** Write `0xDA13=0x02` (BLOCK unlisted PIDs, PASS table entries), zero `0xDA81`/`0xDA82`, set `0xDA73 |= 0x02`. To pass all PIDs, write `0xDA13=0x00` and `0xDA73 &= 0x01`.

### Lock Status Registers
* **ATSC 1.0:**
  * `SLV-M 0x0F:0x11 & 0x01` → `tslockstat`
  * `SLV-M 0x09:0x62`: bit 4 = `syncstat`, bit 6 inverted = `unlockdetected`
  * `SLV-M 0x0D:0x86 & 0x01` → `vqlockstat`
  * **Locked:** `vqlockstat && tslockstat`
* **ATSC 3.0:**
  * `SLV-T 0x90:0x10`: `syncstat = val & 0x07` (`6` = LOCK), `unlockdetected = (val >> 4) & 1` (`1` = no OFDM)
  * `SLV-T 0x95:0x40`: bit 5 = `IREG_LOCK_ALPLOCK_OR` (any PLP locked), bits `[3:0]` = per-PLP 3..0 lock
  * **Locked:** `tslockstat && !unlockdetected && syncstat >= 6`

### SNR & RSSI
* **RSSI (`ascot3_read_rssi`):** Enable I2C repeater, write `0x87..88={0xC4,0x41}`, sample IFAGC (`0x59..5A={0x05,0x01}`, read `0x5B`) and RFAGC (`0x59..5A={0x03,0x01}`, read `0x5B`), restore `0x59=0x04, 0x88=0x04, 0x87=0xC0`, read `0x69` (`if_bpf_gc`), apply piecewise gain table, subtract `ifout` (`500` ATSC1 / `400` ATSC3), add `256` (units: `0.01 dBm`).
* **ATSC 1.0 SNR:** `SLV-M 0x0D:0x70..72` (`dcl_avgerr_fine`, 23-bit LE) → `70418 - 100 * sony_math_log10(dcl_avgerr_fine) - 1500` (`0.001 dB`).
* **ATSC 3.0 SNR:** `SLV-T 0x90:0x28..2A` (24-bit BE), `0x90:0x58` mode byte → `sony_math_log10` ratio formula + `33800`/`35800` offset, minus `1500` (`0.001 dB`).

---

## 8. ATSC 3.0 `ALP-div-TS` Decapsulation & A/330 ALP

1. **188-byte TS wrapper** (`cxd2878_alp_feed_raw`):
   * Sync byte `0x47`, 3-byte TS header (`pkt[0..2]`), 185-byte payload (`pkt[3..187]`).
   * Skip NULL PID `0x1FFF`.
   * Check `TEI = pkt[1] & 0x80` (do not reset buffer on TEI PUSI because pointer is unreliable).
   * If `PUSI = (pkt[1] >> 6) & 1`: `pointer = payload[0]`; append `payload[1 : 1+pointer]` to finish prior ALP bytes, drain, reset (if no TEI), then append `payload[1+pointer :]` and drain.
   * Else: append `payload[0:185]` and drain.
2. **A/330 ALP Framing** (`alp.c`):
   * `packet_type = (b0 >> 5) & 0x07`: `0`=IPv4, `2`=Compressed IP, `4`=LLS (`0x01`=LMT, `0x02`=RDT, 5-byte prefix), `6`=Extension, `7`=MPEG-2 TS.
   * `PC = (b0 >> 4) & 1`:
     * `PC=0, HM=0`: 2-byte header, `len = ((b0 & 7) << 8) | b1`, total `2 + len`.
     * `PC=0, HM=1`: 5 extra length MSBs in `b2[7:3]`, optional `SIF` (`b2 & 2`) + `HEF` (`b2 & 1`).
     * `PC=1, S/C=0`: Segmented (`seg_sn = b2[7:3]`, `LSI = b2[2]`, `SIF = b2[1]`, `HEF = b2[0]`).
     * `PC=1, S/C=1`: Concatenated (`length_msb = b2[7:4]`, `count = b2[3:1]`, `num_pkts = count + 2`, 12-bit packed component lengths).

---

## 9. Upstream Quirks Noted in `ref/cxd28xx`
1. `cxd2878.c:365,438`: `rdata[0]&0x3F!=0x30` parses as `rdata[0] & (0x3F != 0x30)` in C; `poc_tuner.py` fixes this to `(rdata[0] & 0x3F) != 0x30`.
2. `cxd2878.c:400`: `waittime` uninitialized in `cxd2878_atsc_softreset`; initialized to `0` in `poc_tuner.py`.
3. `cxd2878.c:4772,5487`: `cxd2878_set_frontend` holds `i2c_lock` when calling `cxd2878_init`, which locks it again.
4. `cxd2878.c:4820`: `CXD6802` `SLV-T 0x9C:0x10..13` zeroing is intentionally skipped for ATSC 3.0 compatibility.
5. `cxd2878.c:5324`: `SYS_ATSC3` / `SYS_ATSC` SNR reporting subtracts `1500` millidB (`1.5 dB`).
