# Printer error codes

What Farm Send says when a printer pauses or stops, and where each meaning comes from. Read 2026-12-02.

## Elegoo Centauri Carbon 2

The printer sends a list of numbers in `machine_status.exception_status` (method 1002). The meanings are
ElegooSlicer's own: the exception table in its LAN printer page,
`resources/plugins/elegoolink/web/lan_service_web/index.html` inside the ElegooSlicer AppImage (the build
installed here on 2026-12-02). Farm Send shows the text with the code, and an unknown code as "code N".

Not yet seen live: a CC2 runout reporting 1211 or 109 while paused. ElegooSlicer's page reads the same
field, so it should.

| Code | Elegoo name | Farm Send text |
|---|---|---|
| 101 | BedHeatFailed | failed to heat the bed |
| 102 | BedTempSensorDisconnected | bed temperature sensor disconnected |
| 103 | NozzleHeatFailed | failed to heat the nozzle |
| 104 | NozzleTempSensorDisconnected | nozzle temperature sensor disconnected |
| 105 | NozzleTempSensorShorted | nozzle temperature sensor shorted |
| 106 | BedTempSensorShorted | bed temperature sensor shorted |
| 107 | ToolheadOverheatingProtection | toolhead overheating protection |
| 108 | BedOverheatingProtection | bed overheating protection |
| 109 | FilamentRunout | filament ran out |
| 205 | ChamberTempSensorDisconnected | chamber temperature sensor disconnected |
| 206 | ChamberTempSensorShorted | chamber temperature sensor shorted |
| 304 | ZHomingFailed | Z-axis homing failed |
| 401 | AccelerometerChipError | accelerometer chip error |
| 605 | PressureSensorDataError | pressure sensor data error |
| 701 | MainboardFanError | mainboard fan error |
| 702 | HeatbreakFanError | heatbreak fan error |
| 703 | ModelFanError | model fan error |
| 704 | LevelingFailed | leveling failed |
| 705 | AuxiliaryFanError | auxiliary fan error |
| 706 | CaseFanError | case fan error |
| 707 | ToolheadFrontCoverDetached | toolhead front cover detached |
| 801 | MainboardExtruderCommunicationError | mainboard-extruder communication error |
| 802 | LevelingSensorControllerCommunicationError | leveling sensor communication error |
| 803 | CriticalSystemError | critical system error |
| 901 | ChamberTempTooHigh | chamber temperature too high |
| 902 | ChamberTempOverheatingProtection | chamber overheating protection |
| 903 | MainboardDriverUnitOverheatingProtection | mainboard driver overheating protection |
| 904 | UDiskStorageSpaceNotEnough | USB drive is full |
| 905 | UDiskReadException | USB drive read error |
| 906 | VersionUpdateFailed | update failed |
| 1101 | ExhaustVentOpenFailed | exhaust vent failed to open |
| 1102 | ExhaustVentCloseFailed | exhaust vent failed to close |
| 1103 | XAxisMotor | X-axis motor error |
| 1104 | YAxisMotor | Y-axis motor error |
| 1105 | ZAxisMotor | Z-axis motor error |
| 1106 | ExtruderMotor | extruder motor error |
| 1210 | CanvasCommunicationError | CANVAS communication error |
| 1211 | FilamentRunout | filament ran out (CANVAS) |
| 1220 | ExtruderError | extruder error |
| 1231 | FilamentCutFailed | filament cut failed |
| 1232 | CutterHandleNotReleased | cutter handle not released |
| 1241 | LoadingError | filament loading error |
| 1242 | UnloadFilamentAtToolheadFailed | failed to unload filament at the toolhead |
| 1243 | ToolheadExtrusionFailed | filament extrusion failed at the toolhead |
| 1244 | ToolheadExtrusionFailed | filament extrusion failed at the toolhead |
| 1251 | ToolheadExtrusionFailed | filament extrusion failed at the toolhead |
| 1252 | UnloadFilamentAtToolheadFailed | failed to unload filament at the toolhead |
| 1261 | ToolheadFrontCoverDetached | toolhead front cover detached |
| 1262 | CutterHandleNotReleased | cutter handle not released |
| 1263 | ToolheadExtrusionFailed | filament extrusion failed at the toolhead |
| 1264 | ToolheadExtrusionFailed | filament extrusion failed at the toolhead |
| 1265 | ToolheadExtrusionFailed | filament extrusion failed at the toolhead |
| 1266 | FilamentAbnormalAtToolhead_1266 | filament detection error at the toolhead: clear the toolhead and PTFE tube |
| 1267 | FilamentNotDetectedAtToolhead_1267 | no filament at the toolhead: it may be broken inside the PTFE tube |
| 1300 | PrintFileUnavailable | print file unavailable |

## Snapmaker U1

The U1 keeps why it paused in `print_stats.exception` (`id`, `index`, `code`, `message`, `level`) and
empties it when the print resumes or ends (`note_start` in `klippy/extras/print_stats.py`). Source: Snapmaker's
published U1 firmware, github.com/Snapmaker/u1-klipper, commit 7ac453b (2026-11-04).

`id` is the module, `index` which unit (for a toolhead, counted from 0), `code` the problem. A tangle is
raised "oneshot", so it never enters the live `exception_manager` list; `print_stats.exception` has both.

| id | code | Firmware message | Farm Send text | Where in the firmware |
|---|---|---|---|---|
| 523 (toolhead) | 0 | "e<N>_filament runout" | toolhead N+1 ran out of filament | `filament_switch_sensor.py` |
| 523 (toolhead) | 38 | "detect filament tangled!" | filament tangled on toolhead N+1 | `filament_entangle_detect.py` |
| 532 (camera) | 1 | "detected dirty bed" | camera saw a dirty bed | `defect_detection.py` |
| 532 (camera) | 2 | "detected noodle" | camera saw spaghetti | `defect_detection.py` |
| 532 (camera) | 3 | "detected residue" | camera saw residue on the bed | `defect_detection.py` |
| 532 (camera) | 4 | "detected dirty nozzle" | camera saw a dirty nozzle | `defect_detection.py` |
| any other | | the message | the message, with "(error id-index-code)" | |

Seen live: U1-2, 2026-12-02 17:27, toolhead 2 ran out: `id 523 index 1 code 0 "e1_filament runout"`. The U1
first tried to continue from another toolhead holding the same type and color (none did) and only then paused.

The U1 firmware has no cover or door sensor.
