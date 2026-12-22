# Built-in sources

Seven sources ship with battfeed, registered through the same `battfeed.sources` entry-point group third-party packages use. `battfeed sources` prints this list live, with options and availability for *your* machine:

```console
$ battfeed sources
android    Read an Android device battery through ``adb shell`` (dumpsys + sysfs).  [unavailable: requires the Android platform-tools "adb" executable on PATH]
             options: serial=None, adb_path='adb', use_sysfs=True, include_soc=False, backend=None
csvtail    Follow a CSV file that another process is appending to.
             options: path, column_map, unit_scale=None, name='csvtail', encoding='utf-8'
dji        Import DJI Fly app flight records as per-(pack, flight) BDF feeds.
             options: path, ledger_path=None, dji_log_bin=None, api_key=None, include_gps=False
km003c     Read voltage and current from a ChargerLAB POWER-Z KM003C USB-C meter.
             options: transport='serial', port='auto', object_side='output', extended=False
mc3000     Read one bay of a SkyRC MC3000 charger/analyzer.  [unavailable: BLE needs pip install "battfeed[mc3000-ble]"; USB needs pip install "battfeed[mc3000-usb]" (transport="mock" needs neither)]
             options: slot=0, transport='ble', address=None, time_base='collection'
simulator  Simulate a CR2032-ish coin cell under constant-current discharge.
             options: name='simulator', steps_to_empty=3600, discharge_current_a=0.002, full_voltage_v=3.0, empty_voltage_v=2.0, ambient_c=25.0
wmi        Read the laptop/tablet battery through the Windows ``root\wmi`` classes.
             options: name='wmi', instance=None
```

## `simulator`

Deterministic synthetic CR2032-ish discharge; ideal for demos, tests, and service-recipe dry runs. Every option of the synthetic cell (capacity in steps, current, voltage window, ambient) is adjustable, so it can imitate faster or slower cells on demand.

## `csvtail`

Tails a growing CSV log. You supply `column_map` (log column → canonical BDF name) and optional `unit_scale` factors — deliberately config-driven, never guessing column synonyms (vendor-file normalization is batterydf's job). Map a time column to `test_time_second` to use the instrument's own timeline; otherwise the harvester stamps elapsed collection time. Walkthrough: [Tail a live instrument log](../tutorials/tail-a-log.md).

## `wmi` (Windows)

Polls the local laptop/tablet battery via the `root\wmi` classes: voltage, signed current, power, `state_of_charge_percent`, and `cycle_count` where the firmware implements `BatteryCycleCount`. Needs `battfeed[wmi]`, Windows, and a machine that has a battery. `metadata()` adds the pack's nameplate (design and full-charge capacity, design voltage, chemistry, device name, serial, manufacturer) as far as the firmware exposes it, falling back to `Win32_Battery` when `BatteryStaticData` refuses. Supports discovery (`battfeed discover --source wmi` lists the installed packs; `--opt instance=0` pins one on a multi-battery machine). Walkthrough: [Collect your laptop's own battery](../howto/laptop-battery.md).

## `mc3000` (SkyRC MC3000 charger/analyzer)

One bay per source instance (`slot=0..3`), over BLE (`battfeed[mc3000-ble]`), USB (`battfeed[mc3000-usb]`), or the built-in `mock` transport that needs no extra and no hardware — a real end-to-end run for demos:

```console
$ battfeed collect --source mc3000 --opt transport=mock --opt slot=1 --duration 5 --interval 1 --institution LOCAL --cell AA-Bay1
Collected 5 sample(s) from 'mc3000' in 5.0 s -> LOCAL__AA-Bay1__20260811_001.bdf.csv

$ head -3 LOCAL__AA-Bay1__20260811_001.bdf.csv
test_time_second,voltage_volt,current_ampere,cumulative_capacity_ah,surface_temperature_celsius
0.0,4.024,-0.5,-0.0,31.0
1.0,4.024,-0.5,-0.0,31.0
```

Supports discovery (`battfeed discover --source mc3000`, BLE scan on the advertised FFE0 service) and `--opt address=auto` single-device auto-selection.

## `km003c` (ChargerLAB POWER-Z KM003C USB-C meter)

An inline USB-C meter: the battery under test is whatever is plugged into one side of it (a power bank, phone, tablet or laptop). Each poll asks the meter for one ADC reading, the command ChargerLAB documents for its meters, so `--interval` sets the rate (ChargerLAB's own software polls about every 200 ms). Transports: `serial` (default, the meter's virtual serial port, `battfeed[km003c]`), `usb` (the vendor bulk interface, `battfeed[km003c-usb]`) or `mock` (a simulated meter, no extra, no hardware).

`object_side` sets the current's sign for the BDF convention: `output` (default) when the battery under test is on the meter's USB-C plug side, for example a power bank being charged through it; `input` when the battery feeds the USB-C socket side, for example a power bank discharging into a phone. `extended=true` adds the meter's smoothed averages, its internal temperature (left out when the firmware reports none; the tested KM003C never reported one) and the CC1/CC2/D+/D− voltages (non-vocabulary columns, off by default). A failed poll closes the port and the next poll reopens it, so an unplugged and replugged meter recovers within the harvester's retry allowance; replies with another transaction id are discarded.

```console
$ battfeed collect --source km003c --opt transport=mock --opt object_side=input --duration 4 --interval 1 --institution LOCAL --cell PowerBank
Collected 4 sample(s) from 'km003c' in 4.0 s -> LOCAL__PowerBank__20261209_001.bdf.csv
```

Read-only: only the ADC request can be built, and the meter answers it without a session handshake. Connect is refused as well, because on current KM003C firmware it starts a continuous record stream over the serial port. The meter's 1000 samples/s queue needs an authentication step built on keys extracted from ChargerLAB's firmware, which battfeed does not implement. Supports discovery (`battfeed discover --source km003c` lists meters by USB id) and `port=auto` single-meter selection. The serial path has been checked against a KM003C on Windows; the USB path follows ChargerLAB's documentation and the community protocol research and has not been run on hardware yet, and the KM002C has not been tested.

## `android`

Android device battery via `adb shell` (dumpsys + sysfs), pure stdlib — only the platform-tools `adb` executable is needed. `serial=None` re-resolves the device every poll; `serial=auto` pins the single unambiguous device for the run; a fixed serial pins that device. Supports discovery (adb-connected devices plus mDNS wireless-debugging listeners). `include_soc=true` adds a `state_of_charge_percent` column (non-vocabulary, off by default; falls back to dumpsys `level`/`scale` where sysfs is SELinux-blocked).

## `dji`

Imports DJI Fly flight-log records (`*.txt`/`*.dat`) as one BDF file per (aircraft + battery pack, flight), through `battfeed import` — it is a batch source, not a polled one. Wraps the external `dji-log` binary; quarantines malformed files; v13+ record decryption calls DJI's keychain API. Details: [Import logged files](../howto/import-files.md).

## Third-party sources

Anything installed in the same environment that declares a `battfeed.sources` entry point appears in this list automatically, options and availability included. Writing one is a [tutorial](../tutorials/custom-source.md); the contract is three members and a rule about raising on trouble.
