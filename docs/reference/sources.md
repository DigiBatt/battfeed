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
ecoflow    Read one battery pack of an EcoFlow power station from EcoFlow's cloud.
             options: serial='auto', pack='main', host='eu', access_key=None, secret_key=None, api='official', extended=False, min_interval_s=5.0, online_check_s=60.0, timeout_s=10.0, client=None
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

## `android`

Android device battery via `adb shell` (dumpsys + sysfs), pure stdlib — only the platform-tools `adb` executable is needed. `serial=None` re-resolves the device every poll; `serial=auto` pins the single unambiguous device for the run; a fixed serial pins that device. Supports discovery (adb-connected devices plus mDNS wireless-debugging listeners). `include_soc=true` adds a `state_of_charge_percent` column (non-vocabulary, off by default; falls back to dumpsys `level`/`scale` where sysfs is SELinux-blocked).

## `dji`

Imports DJI Fly flight-log records (`*.txt`/`*.dat`) as one BDF file per (aircraft + battery pack, flight), through `battfeed import` — it is a batch source, not a polled one. Wraps the external `dji-log` binary; quarantines malformed files; v13+ record decryption calls DJI's keychain API. Details: [Import logged files](../howto/import-files.md).

## `ecoflow` (EcoFlow power stations)

Reads one battery pack of an EcoFlow power station through EcoFlow's official developer API. The station reports to EcoFlow's cloud over Wi-Fi, and each poll fetches the latest snapshot the cloud holds for it. There is no local network API on the DELTA 2 range, so the station must be bound, in the EcoFlow app, to the same account that owns the developer keys. Request the keys on EcoFlow's developer portal (developer-eu.ecoflow.com for European accounts) and put them in `ECOFLOW_ACCESS_KEY` and `ECOFLOW_SECRET_KEY`; the CLI keeps both out of logs and sidecars. Pure standard library, no extra.

```console
$ battfeed discover --source ecoflow
$ battfeed collect --source ecoflow --opt extended=true --interval 5 --institution LOCAL --cell delta2
```

Each sample carries `voltage_volt`, `current_ampere` (positive while the pack charges), `surface_temperature_celsius` from the cell thermistors, `state_of_charge_percent` and `cycle_count`. `--opt extended=true` adds columns outside the BDF vocabulary: state of health, design, full and remaining capacity, highest and lowest cell voltage and temperature, MOSFET temperature, the pack's and the station's power flows, and one column per cell voltage and cell thermistor when the snapshot has the full list. `--opt pack=extra` (DELTA 2) or `extra1`/`extra2` (DELTA 2 Max) reads an extra battery instead of the main pack, one pack per source instance. `--opt host=us` or `global` selects another API region; a key used against the wrong region fails with EcoFlow error 8513.

The source paces itself for a cloud API. It fetches at most once per `min_interval_s` (5 s by default) whatever the harvester interval, and while the device list reports the station offline it returns no samples rather than repeating the cloud's last snapshot. Sample times are fetch times, not measurement times. `--opt api=mock` runs a simulated DELTA 2 with no keys and no network, for dry runs of a pipeline. Written against the DELTA 2 family's quota names (`bms_bmsStatus.*`); the current sign was checked against two recorded snapshots and should be confirmed on a live charge.

## Third-party sources

Anything installed in the same environment that declares a `battfeed.sources` entry point appears in this list automatically, options and availability included. Writing one is a [tutorial](../tutorials/custom-source.md); the contract is three members and a rule about raising on trouble.
