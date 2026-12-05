# J2208-family band — BLE protocol

Recovered from the companion app, then verified live against a physical band of
this family — a **Hume Band V2**, advertised name
`Hume Band V2 <last 4 hex of MAC>`, firmware v0.0.3.9. A second family member, a **J2208A** sold as
**JCVitalPro** (Jstyle, package `com.jstyle.jcvitalpro`), advertised name
`J2208A <last 6 hex of MAC>`, firmware 0.6.6.8, was later verified the same way;
differences are called out below and collected in
[the JCVitalPro / J2208A section](#jcvitalpro--j2208a-findings-firmware-0668).

Source: `com.elink.fittrackhealth.pro` ("FitTrack Health") v9.22.3
(versionCode 5824), Play Store. Relevant code is **unobfuscated Kotlin/Java**
in `com.example.watch_flutter_plugin.humeBandJ2208` — `J2208` being the band's
ODM model code, and the most brand-neutral name this protocol has.

> **Sample values in this document are illustrative.** Frame layouts, opcodes,
> strides and firmware behaviour are real and verified; the physiological
> numbers shown alongside them are representative placeholders, not
> measurements from a real person. Device addresses are placeholders too.

## Summary

| Question | Answer |
| --- | --- |
| Encrypted? | **No.** Plaintext ATT, no LE Secure Connections requirement. |
| Auth handshake? | **None.** Discover services → enable notify → send commands. |
| Pairing/bonding? | **Not required.** The band never appears in Android's bonded list. |
| Raw PPG available? | **No on V2 firmware** — `0x3A` returns a well-formed frame of 75 zeros in every condition. See below. |
| Raw ECG available? | No. Mode opens (`0x99`), but no waveform is ever pushed. |
| Live metrics? | **Yes** — `0x28` streams HR/SpO2/HRV/temp at ~2 Hz. |

## Provenance — this is an ODM design, not a brand's

Worth establishing first, because it explains most of the protocol's oddities
and tells you which other hardware this document applies to.

The app is a Flutter shell whose BLE plugin is left at the default template
package name `com.example.watch_flutter_plugin` — nobody renamed it. It is a
**multi-brand binary**: the string pool carries `Hume`, `FitTrack` and `Dara`
side by side, all served by the same code paths.

Inside, the device support splits cleanly by ODM:

| Product line | Stack in the APK |
| --- | --- |
| Body-composition scales | `com.qingniu.qnble`, Lefu (`LEFU-CF818` OTA blobs), `libyolanda_calc.so` — Guangdong/Shenzhen scale ODMs |
| **The band** | `humeBandJ2208`, with Jieli (`com.jieli.jl_bt_ota`), Realtek/Realsil and Telink OTA stacks |

The band path is essentially free of the scale vendors' code — it is a separate
ODM product, model **J2208**, on a stock Chinese SoC stack using the generic
`fff0/fff6/fff7` profile common to low-cost Shenzhen fitness bands.

The clearest evidence is the app's own device resolver, which classifies
hardware **by advertised name**:

```
startsWith "hume band v2" | "2301b" | "x3b"  ->  V2
otherwise                                    ->  V1
```

`2301B` and `X3B` are bare ODM model codes, not brand names. A vendor's own app
treating them as first-class only makes sense if the same reference design
ships under those names to other buyers. Both generations share this data
protocol; only firmware update differs (V1 custom, V2 Nordic DFU via `FE59`).

**Practical upshot:** nothing here is specific to one brand. Any band in the
J2208 family should answer the same commands. A Hume-badged V2 and a
JCVitalPro-badged J2208A have been tested; the rest is inference from the model
list above. The JCVitalPro app uses the same GATT profile, framing and opcodes
(it is a Jstyle SDK app; the Hume app is a Flutter shell around the same SDK).

## GATT profile

| Role | UUID |
| --- | --- |
| Service | `0000fff0-0000-1000-8000-00805f9b34fb` |
| Write | `0000fff6-...` (`read,write,write-without-response`) |
| Notify | `0000fff7-...` (`notify`, CCCD `2902`) |

A second vendor service `0000190e-...` exposes `0004`
(read/write/write-without-response) and `0003` (notify). **It is unused.**
Probed on the live band: `0004` reads back a constant single byte `0x37`,
`0003` never notifies, and writes using the `fff0` framing draw no response.
Nothing in the entire decompiled app references the service — it is leftover
from the SoC vendor's reference firmware, not a data path.

The app negotiates MTU 153, which caps notification payloads at ~156 bytes.

## Framing

Commands are **always exactly 16 bytes**:

```
byte[0]      opcode
byte[1..14]  arguments (zero padded)
byte[15]     checksum = sum(byte[0..14]) & 0xFF
```

The "CRC" is a truncated additive checksum, not a real CRC:

```
checksum(frame):
    s = 0
    for each byte b in frame[0 .. len-2]:
        s = (s + b) mod 256
    frame[len-1] = s
```

Notifications reuse the request opcode in `byte[0]`. **`byte[1] == 0xFF` means
the firmware rejected the command.** Multi-sample payloads pack **uint16
little-endian** values starting at **offset 3**.

## Opcodes

From `humeBandJ2208/constant/DeviceConst.java`. Status column reflects what
the V2 unit actually did.

| Opcode | Name | Status |
| --- | --- | --- |
| `0x01` | SetDeviceTime | works — BCD `yy mm dd HH MM SS`; the vendor app sends it on every connect |
| `0x02` | SetPersonalInfo | works — `[sex][age][height cm][weight kg][step length cm]`, see below |
| `0x09` | real-time steps | works — `09 01` starts a stream, `09 00` stops it, see below |
| `0x0B` | SetStepGoal | per SDK, see below (not exercised on hardware) |
| `0x23` | SetAlarm | **works** — writes the whole alarm table (up to 197 bytes), see [Reminders](#reminders--alarms-and-sedentary-alert) |
| `0x25` | SetSedentary | **works** — see [Reminders](#reminders--alarms-and-sedentary-alert) |
| `0x26` | GetSedentary | **works** — same layout as `0x25` |
| `0x57` | alarm table | **works** — `57 00` reads, `57 99` deletes |
| `0x03` | SetDeviceInfo | sent by the vendor app on connect; payload not decoded |
| `0x12` | reset / power off | `12 00` **factory reset, destructive**: wipes steps, sleep, HR, HRV, temperature, SpO2 and totals history. `12 01` powers the band off (history kept). See [below](#factory-reset-unlink-and-workout-mode) |
| `0x87` | SetBpCalibration | **works** (JC Wear app) — `87 [dia-10][dia+10][sys-10][sys+10]`, see [below](#blood-pressure-calibration-0x87--0x88) |
| `0x88` | GetBpCalibration | **works** — same four bytes; `3c 50 6e 82` (120/70) before any calibration |
| `0x16` | workout event (notify) | `16 06 01` started, `16 06 00` ended; `16 08 xx` unknown |
| `0x17` | workout poll | **works** — answered by `0x18` about once a second |
| `0x18` | workout data (notify) | **works** — 20 bytes: HR, steps, elapsed seconds, two floats; `18 ff` ends a session |
| `0x19` | workout control | **works** — `19 01/02/03/04 [sport]` start/pause/resume/stop, `19 05` state; sport table below |
| `0x04` | GetDeviceInfo | works — units, night mode, base HR at `[9]`, brightness |
| `0x13` | GetDeviceBatteryLevel | works — `byte[1]` = percent |
| `0x3E` | GetDeviceName | works — ASCII from `[1]`, the 4 hex digits ending the MAC |
| `0x4B` | GetStepGoal | works — `[steps u32][exercise u16][distance u16][calories u16][sleep u16]`, see below |
| `0x63` | PPI history | works on J2208A/JCVitalPro — pulse intervals in ms, see below |
| `0x5A` | GPS history | no response at all |
| `0x5C` | sport sessions | **works** — `5c ff` empty until a workout has run, then 22-byte records, see [workout mode](#factory-reset-unlink-and-workout-mode) |
| `0x22` | GetDeviceMacAddress | works — `byte[1..6]` = MAC |
| `0x27` | GetDeviceVersion | works — see below |
| `0x2A` | SetAutomatic | works — sets the band's own logging interval |
| `0x2B` | GetAutomatic | works — see below |
| `0x28` | StartDeviceMeasurement | works — see below |
| `0x39` | PPG block | **rejected** (`39 ff`) |
| `0x3A` | openPPG / raw PPG block | **works — the raw waveform channel** |
| `0x3B` | GetPpgPPGSensor | **rejected** (`3b ff`) |
| `0x41` | GetDeviceTime | works — BCD, see below |
| `0x71` | GetECGwaveform | **rejected** (`71 ff`) |
| `0x98` | stopEcgPPg | works |
| `0x99` | OpenECGPPG | works — replies `99 0a` |
| `0x9B` | openRRIntervalTime | **rejected** (`9b ff`) |
| `0x9C` | GetEcgPpgStatus | **rejected** (`9c ff`) |
| `0xAA` | ECG data (notify) | not observed |
| `0xAB` | PPG data (notify) | not observed |

## History download

This is the useful part: the band stores several days of data and hands it
over with no authentication.

### Request

```
[0]=opcode  [1]=mode  [2..3]=0  [4..9]=BCD yy mm dd HH MM SS
```

`mode`: `0` = start, `2` = continue, `0x99` = delete. **An all-zero date means
"everything you have"**; supplying a date restricts the range. Daily totals
(`0x51`) take a date only, no time.

### Response and paging

The band streams notifications, then waits to be prompted again. The app
re-sends `mode=2` every 50 packets (`HumeBandAdapter.dataCount`), but bursts
are often shorter than that, so prompting on idle is more reliable.

**End of data is the byte pair `<opcode> FF`.** Usually a standalone 2-byte
packet; `0x51` appends it to the final data packet instead. Matching only
"last byte is 0xFF" gives false positives and truncates the download.

### Record layouts

Every record carries a BCD timestamp at `+3..+8` (`yy mm dd HH MM SS`),
except daily totals which are date-only at `+2..+4`. Verified against a live
V2 band:

| Type | Opcode | Stride | Payload from +9 | Result |
| --- | --- | --- | --- | --- |
| totals | `0x51` | 26 or 27 | see below | 6 days |
| steps | `0x52` | 25 | u16 steps, u16 kcal/100, u16 km/100, 10 sub-counts | 226 recs |
| sleep | `0x53` | 130-byte block (1-min units) or stride 34 (5-min units) | `[9]`=count, then 1 stage byte per unit | 17 blocks |
| HR | `0x55` | 10 | u8 bpm | 480 recs, 1/10 min |
| HRV | `0x56` | 15 | hrv, vascular age, hr, stress, sys, dia | 96 recs |
| SpO2 | `0x66` | 10 | u8 percent | 192 recs |
| temperature | `0x65` | 11 | u16 LE x 0.1 degC | 1148 recs, 1/5 min |
| pulse intervals | `0x63` | variable (115 on 0.6.6.8, 123 per SDK) | u16 LE ms from +11 | see below |

Daily totals (`getStepCount` picks stride 26 or 27 from packet length):
date at `+2..+4`, then u32 LE steps `+5`, exercise `+9`, distance/100 `+13`,
calories/100 `+17`, goal `+21` (u8 at stride 26, u16 at 27), active minutes at
`stride-4`. `exercise` is in **seconds**, not minutes (the SDK calls it minutes).
The `goal` field read a small constant on the J2208A rather than the step goal;
its meaning is unresolved, so do not use it as the goal.

**Empty on V2 firmware:** `0x54` dynamic HR, `0x60` SpO2, `0x62` temperature.
Their populated equivalents are `0x55`, `0x66` and `0x65` respectively — the
SDK exposes both variants and only one is used.

### Validation

Detailed step records (`0x52`) summed per day match the daily totals (`0x51`)
exactly across all five stored days — independent confirmation that both
layouts are decoded correctly. HR, SpO2 and temperature all fall in
physiological ranges with no implausible values.

### Sleep stage codes

| Code | Stage |
| --- | --- |
| `1` | deep |
| `2` | light |
| `3` | REM |
| `5` | awake |

The mapping is **not** recoverable from the app: the Kotlin plugin passes the
raw byte array straight through, and the Dart `_mapSleepStage` is compiled
into `libapp.so` with a hash-ordered string pool, so the enum table cannot be
read off.

Derived instead from the shape of the recorded data across several nights:

- `2` is always the stage at sleep onset — that is light sleep by definition.
- `1` first appears in the first hour or so after onset, which is where deep
  sleep normally falls.
- `3` never appears until well over an hour in. REM latency in healthy adults
  is 70–110 min, and nothing else explains a stage systematically absent from
  the start of every night.
- `5` occurs in short scattered bouts of a few minutes — wake epochs.
- The resulting proportions land inside the normal adult ranges (light 50–60%,
  deep 13–23%, REM 20–25%), which is a further consistency check.

**Cross-checked against the vendor app** (JCVitalPro sleep screen, one full
night, band synced the same morning): deep/light/REM minutes from codes 1/2/3
agreed with the app's within a few minutes each, total sleep agreed within about
a minute, and the sleep window start and end times matched exactly. So the
mapping is now confirmed, not just plausible. Residual differences are
unexplained (see the block layout below). Percentages in the app are of sleep
time, not time in bed; efficiency is sleep time / time in bed.

#### Sleep block layout (0x53, 130 bytes)

```
[0]=0x53 [1]=block index (0 = newest) [2]=0
[3..7]   BCD yy mm dd HH MM      <- no seconds; byte [8] is NOT a second
[8]      unknown (seen 0,1,2,3,4)
[9]      count of valid bytes that follow (max 120)
[10..]   one stage byte per minute, zero padded to 130 bytes
```

Notes from a full night:

- A night is several blocks, newest first. A full block covers 120 minutes; the
  last block of the night is short.
- When a block is shorter than 120, the **next block starts about 8 minutes
  after `start + count`**. Those gaps are not stage bytes. Counting them as
  awake time brought time-in-bed and awake minutes in line with the app.
- The stage code `5` (awake) occurs only a few minutes per night; the rest of
  the app's awake time falls in the gaps above.
- Occasionally the first byte after the count is not a stage code (seen `0x09`,
  `0x1e`, `0x1f`). Meaning unknown; it appears to be counted in `[9]`. Treat it
  as a non-stage byte.
- Stride-34 sleep records (other firmware) use **5-minute** units, not 1-minute.

#### Sleep: what a second night showed (Dec 3-4, blocks + `0x55` HR + `0x56` HRV)

Heart rate and HRV for a night are **not** in a separate sleep record: they come from the normal
`0x55` and `0x56` histories, and line up with the `0x53` stages by timestamp. Over 02:04-06:25:

| Stage | HR records | mean HR | min HR | mean HRV |
| --- | --- | --- | --- | --- |
| deep | 20 | 52.4 | 50 | 36.7 ms |
| light | 35 | 54.6 | 48 | 40.3 ms |
| REM | 6 | 53.2 | 50 | 34.3 ms |
| awake | 1 | 72 | 72 | - |

- **The gap between blocks is awake.** Blocks ended 05:12/05:13 and the next began 05:20. HR in
  that hole read 72, 72 and 97 bpm (asleep: 48-58), and the user got up at 06:25, where HR read 97
  then 108. This supports counting the ~7-8 minute gap as awake, not just "it matched the app".
- **The stray byte (`0x1e`) appears at the start of a block that begins a sleep episode**: the
  first block of the night, and the block right after the wake gap. The block that continues
  directly from the previous one (04:03, no gap) has none. Earlier nights fit the same pattern
  except one block. Its meaning (`0x1e`, `0x09`, `0x1f` seen) is still unknown. Falling-asleep
  latency in minutes is a guess, not evidence.
- **`count` and the data disagree by 1-2 bytes.** Blocks of 65 and 69 declared stages held 66 and
  70 non-zero stage bytes. We keep `count`, so the last stage of a block can be dropped (about a
  minute). Unresolved: it needs a night checked minute by minute against the vendor app.
- **Header byte 8** read 1, 4 and 2 on the three blocks. No relation to stage, count or HR found.
- REM HR was not higher than light or deep sleep here, and only 6 records fall in REM, so HR
  alone can't be used to confirm REM.

### `0x28` — measurement

Request, from `BleSDK.StartDeviceMeasurementWithHrv(start, openPPG, openPPI)`:

```
[0]=0x28  [1]=1  [2]=start  [3]=openPPG  [4]=openPPI
```

Response (repeats ~2 Hz while running):

```
[1] type   1=HRV 2=heart 3=SpO2 4=temperature
[2] heart rate (bpm)
[3] SpO2 (%)
[4] HRV
[5] stress
[6] systolic     [7] diastolic
[8..9] temperature x 0.1 degC, uint16 LE
```

Off-wrist the frame is well-formed with a zero heart rate — HR reads 0 with no
skin contact — e.g. `2801000000000000650100000000008f` → HR 0, temp 35.7 °C.

**Type 2 (heart) is the live-streaming path.** Worn, it pushes a fresh reading
roughly twice a second (illustrative: 78, 77, 76, 74, 74, 73 bpm). Types 3 and
4 warm up over ~30 s and then report a full panel — HR, SpO2, HRV, stress and
temperature together, all populated. Type 1 (HRV) returns the last cached
reading immediately, then zeros while it re-measures.

This is the closest thing to raw access the firmware offers: derived values,
but live and at 2 Hz rather than the 10-minute history interval.

### `0x3A` — raw PPG: present in the SDK, empty in the firmware

**Request/response, not a push stream.** Each `3a 01 …` request returns one
notification of exactly **153 bytes**: 3 header bytes then 150 bytes of
payload = **75 uint16 LE samples**.

**Every sample is zero on V2 firmware.** Tested off-wrist; on-wrist with a
confirmed pulse (the `0x28` live channel streaming plausible heart rates at
the same moment); before and after opening ECG/PPG mode via `0x99`; and with
`openPPG`/`openPPI` flags set on `0x28`. The frame is always well-formed and
always empty.

This is the same pattern as `0x54`/`0x60`/`0x62`: the shared ODM SDK exposes
the capability, this firmware build does not implement it. An earlier reading
of the decompiled constants suggested raw PPG was available — the constants
are there, the data is not.

The app's parser (`ResolveUtil.getDoublePPGData`) does nothing more than
unpack the payload as consecutive unsigned 16-bit little-endian integers:

```
for i in 0 .. (len(payload) / 2) - 1:
    sample[i] = payload[2i] + payload[2i + 1] * 256
```

Sample rate is **not yet established** — it needs a capture with the band worn
so real values can be counted against wall-clock time.

### `0x27` — firmware version

`ResolveUtil.getDeviceVersion` joins bytes `[1..4]` with dots (the loop starts
at `i = 1`, so the opcode is excluded).

```
27 00 00 03 09 26 07 07 00 00 19 06 06 00 09 95
   \_______/  \______/
    version    build date (BCD)
```

Observed: **v0.0.3.9**, build `26 07 07` = 2026-07-07. The app only reads the
first four bytes; the build date is not surfaced in the UI.

That date also explains the stray all-zero `2026-07-07` row in the daily
totals — it is the firmware epoch, not a day you wore the band.

### `0x2A` / `0x2B` — automatic background monitoring

This is the setting that controls how often the band records to its own
history, with no BLE connection involved. Changing it is the cheapest way to
raise history resolution.

`0x2B` reads, `0x2A` writes. Both share a layout:

```
2b 02 0000 2359 ff 0a00 01
   |  |    |    |  |    metric: 1=HR 2=SpO2 3=temp 4=HRV
   |  |    |    |  interval, u16 LE minutes
   |  |    |    weekday bitmask (0xff = every day)
   |  |    window end, BCD HH MM
   |  window start, BCD HH MM
   enabled: 2 = on, 0 = off
```

The JCVitalPro app writes mask `0x7f` (seven days) with the 00:00–23:59 window;
`0xff` and `0x7f` both behave as every day. To avoid changing it, write back
the mask the band reported.

To read, send `2b <metric>`. `BleSDK.SetAutomatic` always writes a full-day
00:00–23:59 / all-days window, so the window and mask fields appear fixed in
practice, but the firmware stores whatever you send.

Factory defaults on this unit:

| Metric | Interval |
| --- | --- |
| HR | 10 min |
| SpO2 | 30 min |
| temperature | 5 min |
| HRV | 60 min |

These match the observed spacing of every history record type exactly, which
confirms the field is the sampling interval and not something else.

**Verified end to end.** HR was changed 10 min -> 5 min and the history
re-read 13 minutes later. Records before the change sit on a 10-minute grid;
records after it sit on a 5-minute grid (`15:00`, `15:10`, `15:15`). The
firmware honours the setting, and it applies with nothing connected — the
band logs on its own schedule.

Two operational notes:

- Occasional off-grid records appear (e.g. `15:06:23`), presumably logged by
  an on-demand measurement rather than the automatic timer.
- Gaps appeared at 14:00 and 14:20, during a stretch of running live
  measurements and repeated history syncs. Plausibly the automatic sample is
  skipped while the sensor is busy with an on-demand measurement, though two
  missing samples is not enough to call it proven.

### `0x41` — device time

Response is **BCD**, not binary:

```
41 26 07 27 12 24 47 01 f4 ...
   yy mm dd HH MM SS
```

`0x26 0x07 0x27` read as BCD = 2026-07-27, matching the host clock.

## Naming caution

The app's constant names for the two realtime channels are swapped relative to
what they carry:

- opcode `0x9B` → `BleConst.realtimePPGData`, but stores a **PPI** value
- opcode `0x3A` → `BleConst.realtimePPIData`, but stores **PPG samples**

Trust the payload, not the constant name.

## JCVitalPro / J2208A findings (firmware 0.6.6.8)

Verified on a physical J2208A (JCVitalPro), including by capturing the vendor
app's traffic with Android's Bluetooth HCI snoop log. Everything else in this
document applies unchanged: same GATT profile, framing, history paging.

### `0x63` — pulse-to-pulse (RR/PPI) intervals

History type like the others (`63 00 00 <BCD time>` request). Each record:

```
[0]=0x63  [1..2]=record index (u16 LE)  [3..8]=BCD yy mm dd HH MM SS
[9],[10]  header bytes, meaning unknown
[11..]    u16 LE intervals in milliseconds; 0 = unused slot
```

The SDK documents 123-byte records (56 intervals). This firmware sends **115
bytes (52 intervals)**, so record boundaries are found by scanning for the next
`63 <index+1> 00 <valid BCD time>` rather than by stride. Values fall in a
plausible heartbeat range (roughly 500–1000 ms), making this the raw material
for HRV. A first record can contain runs of one repeated value that look like
filler. `tools/j2208.py history --type ppi` implements the parse.

### `0x02` — personal info

```
02 [sex] [age years] [height cm] [weight kg] [step length cm, optional]
```

`sex`: 0 = female, 1 = male (per the SDK). Values are plain integers, not BCD.
The band stores **age**, not date of birth; the app computes it. The band acks
with `02 00 .. <checksum>`. Whether the band needs these at all (versus the app
computing calories itself) is not established.

### `0x4B` / `0x0B` — goals

`0x4B` returns, little-endian:

```
4b [steps u32] [exercise u16] [distance u16] [calories u16] [sleep u16]
```

Units per the SDK: exercise minutes, distance km, calories kcal, sleep minutes.
Factory default read back as steps = 10000 and zeros for the rest. `0x0B`
writes the same layout. The write was **not** exercised on hardware: the
vendor app never sent it in captures (its goal edits did not persist), so the
write frame is verified only against the SDK and the read layout.

### `0x09` — real-time steps (stream)

`09 01 [withTemp]` **starts** a stream of notifications; `09 00` stops it. It is
not a one-shot read. Reply layout (checked against the daily totals):

```
[1..4]   steps u32        [5..8]  calories/100 u32   [9..12] distance/100 u32
[13..16] exercise seconds [17..20] active minutes
[21] HR  [22..23] temperature x0.1 degC u16 LE  [24] SpO2
```

### HRV records (`0x56`) — verification

For a full night the first payload byte (`hrv`) had the same mean and minimum
as the vendor app's sleep HRV panel, so it is HRV in **milliseconds**. HR (`0x55`)
and SpO2 (`0x66`) over the same night also matched the app's averages and
minimums. The app's whole-day HRV average and maximum did not match the
band's records for that date exactly (different day window or smoothing).
The remaining fields (`vascular_aging`, `hr`, `stress`, `bp_sys`, `bp_dia`)
are still **unverified**: the last two look like blood-pressure-sized numbers,
but the app's derived stress and blood-pressure screens may be computed
app-side from other inputs.

### Vendor-app behaviour worth knowing

- It writes with Write Request (with response); the tools here prefer
  write-without-response, which the band also accepts.
- Several of its scores (strain, recovery, balance, stress, blood-pressure
  insight, sleep score) are app-computed, not band fields.
- Goals and some profile edits did not persist in the app version tested.

## Reminders — alarms and sedentary alert

Decoded from two btsnoop captures of the vendor app in which every field was
changed one at a time with a known value, then cross-checked against the band's
own read-back. The band vibrates for both (the alarm was confirmed: the 1 Hz
`0x09` realtime stream went silent for ~22 s starting at the alarm time). The
sedentary alert has **not** yet been seen to fire.

**Days mask** (both features): one byte, **bit 0 = Sunday … bit 6 = Saturday**.
`0x7F` every day, `0x3E` Mon–Fri, `0x0F` Sun–Wed, `0x30` Thu+Fri, `0x41` Sat+Sun.
**Times are BCD; counts are plain binary.**

### `0x25` write / `0x26` read — sedentary alert

Normal 16-byte frame:

```
25 [startH][startM] [endH][endM] [days] [cycle min] [min steps] [enable]
    BCD      BCD     BCD   BCD    mask    binary      binary      0 / 1
```

Vendor default: `25 09 00 18 00 7f 5a 64 00` (09:00–18:00, every day, 90 min,
100 steps, off). Set to 08:00–17:00, Sun–Wed, 80 min, 150 steps, on:
`25 08 00 17 00 0f 50 96 01`. `0x26` returns the identical layout with `26` as
the opcode (verified byte for byte against what was written). Ack: `25 00 …`.
`cycle` and `min steps` are one byte each, so they cap at 255.

### `0x23` write / `0x57` read / `0x57 99` delete — alarms

The band holds an **ordered table of at most five alarms** and the vendor app
(JCVitalPro 2.0.7.6) offers **three types**. There is no per-alarm command:
every create, edit and delete is a **rewrite of the whole table**.

Write — one 39-byte block per alarm, in index order, then a 2-byte end marker:

```
23 [N] [idx] [enable] [type] [hour] [min] [days]  00 × 31      ← block, repeated N times
23 ff                                                          ← end marker
```

- `N` = total alarms in the table (1–5), repeated in every block; `idx` = this
  alarm's 0-based position. Frame length is `39·N + 2` (41, 80, 119, 158, 197).
- `enable` 0/1. `hour`, `min` are **BCD**. `days` is the bit0 = Sunday mask.
- `type`: `01` = default (the app's unnamed first choice), `02` = Take
  medicine, `03` = Drink water. Those are the only three the app offers.
- The trailer `23 ff` is a constant end marker, not a checksum.
- The frame is longer than the usual 16 bytes, up to 197. The vendor app
  negotiates MTU 153 and sends it as one long write.
- Ack: `23 [idx]` for each block **in the order the blocks were sent**, then
  `23 ee`. E.g. five blocks → `23 00 23 01 23 02 23 03 23 04 23 ee`. `23 ff` is
  a rejection.
- **Create:** the app sends the new alarm's block *first* (`idx` = N−1), then
  the existing ones in index order. **Edit** and **delete** send the full table
  in index order with the change applied; after a delete the indexes close up
  (alarm at idx 2 becomes idx 1). The band acked both orderings.
- "Turn off" is the same table rewrite with that alarm's `enable = 00`.
- Removing the **last** alarm cannot be written (`N = 0` has no block), so the
  app sends `57 99` instead: `57 99 00 … f0`, which the band echoes. In every
  capture it was used only for that case, so it is treated as "delete the whole
  table". Whether it also accepts an index is untested.

Read — `57 00` returns **one 41-byte page per alarm**, then `57 ff`, which may
arrive merged into the last packet or as its own:

```
57 [idx] 00  [N] [idx] [enable] [type] [hour] [min] [days]  00 × 31
```

With **no alarm stored** the band answers just `57 ff`: "empty", not a rejection.
Read-back matched what was written in every step of a capture that created six
alarms, edited two and deleted five.

The vendor app sends `72 00` right after every `57 00` read; it is never
answered and is undecoded.

## Factory reset, unlink and workout mode

From vendor-app captures (JCVitalPro 2.0.7.6, fw 0.6.6.8).

### `0x12` — factory reset (confirmed)

`12 00 … 00 12`, no arguments; the band echoes it. **Destructive. Do not send it to a band
you care about.** Captured twice: once on the charger (the band did nothing: no reboot, history
unchanged across the next six syncs) and once **off the charger**, where the band powered down.
After that reset every history read came back empty: `0x52` steps, `0x53` sleep, `0x55` HR,
`0x56` HRV, `0x65` skin temperature and `0x66` SpO₂ answered `xx ff`, and `0x51` daily totals
returned a record of zeros. **Not wiped:** `0x63` PPI history (byte-identical before and after),
the MAC and the firmware version. Whether alarms, the sedentary alert, goals, personal info and
the automatic-monitoring intervals revert to defaults was **not** read back in that capture.

The vendor app does not re-send personal info (`0x02`) after a reset, only the usual connect
traffic (`0x01` set-time and so on), so those values may need re-entering.

### Unlink / unpair

Tapped repeatedly, on and off the charger: **no BLE traffic at all**, no new opcode. Unlink is
app-side only; there is no band command to replay.

### Charging

While on the charger the band answers `19 05` and `09 01` with `a9 00 … a9` instead of their
usual replies, and no realtime stream starts. The `0x13` battery reply carries a flag in byte 5:
`00` on every capture taken off the charger, `01` whenever the band was charging
(`13 64 00 41 63 01`). Treat it as a charging flag (inferred from three captures).

### `0x19` / `0x17` / `0x18` / `0x16` — workout mode (inferred)

The vendor app's "activity" section. The phone supplies location; **nothing in this BLE traffic
carries a position** (the band has no GPS: `0x5A` never answers).

- `19 01` starts a session. The band replies `19 01 [yy mm dd HH MM SS BCD]`, the session's start
  time, plus `16 06 01` and `16 08 00` events.
- `19 02` pauses and `19 04` stops (the app's pause then long-press-stop taps). Both are answered
  `19 01`; `19 04` is also followed by `18 ff … 17` and `16 06 00`. After that `19 05` answers
  `19 00` (idle). Resume is probably `19 03` (untested). The same start/poll/pause/stop sequence
  sent from `j2208.py workout` with no vendor app worked on the band.
- While a session runs, `17 00 … 17` about once a second is answered by a 20-byte `18` frame
  (last byte is the sum checksum):

  | bytes | meaning |
  |---|---|
  | 1 | heart rate, bpm (0 for the first ~18 s while the sensor locks, then 66-90 in the test) |
  | 2-5 | step count, u32 LE (0 → 19 over a short walk) |
  | 6-9 | float32 LE: calories, kcal (cross-checked, see below) |
  | 10-13 | elapsed seconds, u32 LE |
  | 14-17 | float32 LE, 0.00708 once steps reached 14, then unchanged: distance, km (unconfirmed) |

  **Units cross-checked.** After a 264 s walk the `0x09` daily-total frame (already verified against
  the vendor app) read 250 steps, 5.78 kcal and 0.11 km for the day, and the workout's last `0x18`
  frame read 163 steps, 3.547 kcal and 0.0736 km. Per step that is 0.0231 vs 0.0218 kcal and 0.44 vs
  0.45 m, so the floats are kcal and km. The distance is steps times the stride, not a measurement.

  **Stored session (`0x5C`).** When a workout stops the band keeps a record, and `5c 00 00 00` reads it
  back (it was `5c ff`, empty, before any workout). One 22-byte record per session, then `5c ff`:

  | bytes | meaning |
  |---|---|
  | 0-5 | start `yy mm dd HH MM SS`, BCD (read back `26 12 05 01 02 11` = the moment `19 01` was sent) |
  | 6 | sport (one sample, run = 0) |
  | 7 | max heart rate (read 86 = the highest HR in the poll stream) |
  | 8-9 | duration in seconds, u16 (264 = the last `0x18` elapsed counter) |
  | 10-13 | steps u32 (163) |
  | 14-17 | calories float32 (3.547, identical to the last `0x18` frame) |
  | 18-21 | zero in the one record seen (the live distance was not stored) |

  The `19 05` reply when idle carries the last sport (`19 00 03` right after a football test).
 The band keeps no GPS: nothing
  in these frames is a position.
- **Sport type** is byte 2 of the `19 01` start frame, and the app repeats it on pause and stop
  (`19 02 09`, `19 04 09`). Seen: `00` run, `01` cycling, `09` walking. Indoor and outdoor/GPS
  running both send `00`: the GPS part is phone-side and the band never learns about it. The band
  accepts any of them (every reply is `19 01`); other types are untried. `19 03` resumes after a
  pause. After a session `19 05` answers `19 00 <last sport type>` (`19 00 01` after cycling).
- **Sport codes** (byte 2), taken by starting every sport in the vendor app's list in turn (43 starts,
  43 `16 06 01` replies, all answered the same way). The code order follows the app's list order:

  | code | sport |
  |---|---|
| `00` | Running |
| `01` | Cycling |
| `02` | Badminton |
| `03` | Football |
| `04` | Tennis |
| `07` | Dancing |
| `08` | Basketball |
| `09` | Walking |
| `0a` | Weightlifting |
| `0b` | Cricket |
| `0c` | Hiking |
| `0d` | Workout |
| `0e` | Table Tennis |
| `0f` | Jump Rope |
| `10` | Sit-ups |
| `11` | Volleyball |
| `18` | Handball |
| `19` | Baseball |
| `1a` | Field Hockey |
| `1b` | Fencing |
| `1d` | Boxing |
| `1e` | Mixed Martial Arts |
| `1f` | Wrestling |
| `20` | Javelin Throw |
| `22` | Pole Vault |
| `23` | High Jump |
| `24` | Rowing |
| `25` | Sailing |
| `26` | Rowing (kayak/canoe icon) |
| `27` | Balance Beam |
| `28` | Artistic Gymnastics |
| `29` | Long Jump |
| `2a` | Shot Put |
| `2b` | Hammer Throw |
| `2c` | Trampoline |
| `2d` | Rings |
| `2e` | Pommel Horse |
| `2f` | Horizontal Bar |
| `30` | Triathlon |
| `31` | Bowling |
| `32` | Skiing |
| `33` | Ice Skating |
| `34` | Treadmill |
| `35` | Spinning |

  Codes not seen: `12`-`17`, `1c`, `21` and everything above `35` (`05` Yoga and `06` Relaxation come from JC Wear) (probably the app's
  main-screen sports and ones it doesn't list). The list had one spot the screenshots didn't show,
  between Jump Rope and Sit-ups; `0f` was started twice, so either Jump Rope was repeated or that
  hidden entry shares the code. Indoor and GPS running are both `00`; `00` and `01` come from the
  earlier capture.
- The app sends `19 03` about 6 s after every start (and again after a pause), so `19 03` is
  best read as "resume / go" rather than only "resume after pause".
- `16 08` / `16 06` are band-originated event notifications; meaning undecoded.

## JC Wear app findings

A second vendor app, **JC Wear**, drives the same band over the same service with Write Commands (no
response) instead of Write Requests. It reuses every frame above and adds:

### Blood-pressure calibration (`0x87` / `0x88`)

`87 [dia-10][dia+10][sys-10][sys+10]` stores a reference reading as two ranges; the band acks
`87 00 … 87`. `88 00` reads it back. Setting 119/69 wrote `87 3b 4f 6d 81`; the band's value before
that was `88 3c 50 6e 82`, which is the same layout with 120/70. One write seen, so the ranges are
"reading plus or minus 10" as the only fit. What the band does with it is unknown.

### Smart alarm

An ordinary `0x23` alarm block with **type `04`** and the byte after the day mask set to `1e` (30):
`23 01 00 01 04 00 45 7f 1e … 23 ff` for 00:45 every day. The band acked it (`23 00 23 ee`) and `57 00`
returned it, including the `1e`. Disabling it is the same block with the enable byte `00`. The JCVitalPro
app only offers types 1-3. The 30 is presumably a wake window in minutes; not tested.

### Power off (`12 01`)

`12 01 00 … 13` powers the band off; it echoes the frame and drops the link. The day's step total
read back after the next connect (35), so history survives, unlike `12 00`. A button press brings it back.

### Exercise modes

`19 01 05` is **Yoga** and `19 01 06 00 0a` is **Relaxation** (the extra bytes read as minutes, 10); the
band answers them like any other session (`16 06 01`, `19 01 <start time>`, `18` polls, `18 ff`
and `16 06 00` at the end). Soccer was `19 01 03`, the same code as "Football" in the JCVitalPro list.
JC Wear polls with `17 00 00 00 00 00 00 02` (byte 7 = 2) where JCVitalPro sends all zeros; the replies
were the same, so that byte is unexplained. Its stop frame sent sport `00` after a type-6 start, and
the band stopped the session anyway, so the band ignores the sport byte on stop.

### Time sync carries a time zone

JC Wear sends `01 yy mm dd HH MM SS 00 2c 01`; the extra `00 2c 01` read as 300, which is the
user's UTC-5 offset in minutes (sign byte `00`). JCVitalPro sends zeros there. The apps also each write
their own `0x02` personal-info frame on every connect, so the last app to connect owns the profile the band
uses for calories and distance.

## Not yet done

What we own: framing and checksum, every history type, live measurements, the auto-monitoring
intervals, sedentary and alarm tables, step goals, the factory reset, and workout mode end to end
(start, poll, pause, resume, stop, 44 sport codes, HR/steps/time). Written and read back by our own
code on the band: `0x2A` intervals, the `0x26`/`0x57`/`0x4B` reads, and the whole workout session.

Open, in rough order of usefulness:

- **Workout details.** The `0x5C` stored-session record is decoded from a single session: the sport
  byte and the four trailing zero bytes need more records (try a cycling or walking session, and
  read `0x5C` after each). Several sessions in one read, and whether the stored list ever fills,
  are unseen. `16 08 00/01` is unexplained.
- **Sport codes never seen:** `12`-`17`, `1c`, `21` and anything above `35`; plus whether
  `0f` appears twice in the app's list or Jump Rope was started twice.
- **Settings.** The only ones with any evidence are those `0x04` GetDeviceInfo reports (units,
  night mode, brightness, from the earlier SDK-derived notes). Whether this band has wrist-raise,
  do-not-disturb, call/message alerts, find-band or a camera shutter is **unknown**: nothing in any
  capture shows them, and neither vendor app was seen offering them. Only a toggle that actually
  exists in an app is worth capturing (one toggle, one capture).
- **Reminders not yet *written* by our own code:** the `0x23` alarm table and `0x25` sedentary frames
  are decoded from vendor-app captures only. Also open: whether `57 99` takes an index, whether block
  order matters on a create, and what the band sends when the sedentary alert fires.
- **`0x72`:** the vendor app sends `72 00`; the band never answered it in any capture.
- **Unknown meanings:** `0x03`, `0xBA`, the `0x63` header bytes, the stray first byte in some sleep
  blocks, the totals `goal` field, the scale of the `stress` and blood-pressure fields in `0x56`, and
  the byte-5 charging flag in the battery frame (seen in three captures, not tested on purpose).
- Write commands still untested on hardware: the goal write (`0x0B`).
- JC Wear leftovers: the `17` poll's byte 7, the smart alarm's wake window (30), what the band does with the blood-pressure ranges, and the other JC Wear exercise modes.
- `0x99` mode-byte variants: `OpenECGPPG(i, i2)` takes a second argument that may be a sample rate;
  only `i2 = 0` was tried.
- How far back history goes before it rolls over (~4-5 days observed, not bounded precisely).

Closed off by testing: raw PPG (`0x3A`) and ECG waveform are not implemented on this firmware;
`0x5A` GPS returns nothing (the phone supplies location for GPS sports); `0x5C` is the sport history and now returns stored workouts; the unpair button sends no
BLE traffic at all; `0x190e` is unused vendor leftover; `0x27` is version + build date; sleep stage
codes are deep/light/REM/awake = 1/2/3/5.
