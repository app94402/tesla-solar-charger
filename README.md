# Solar-surplus Tesla charging (off-grid)

Sets a Tesla's charging current every 10 seconds from live solar output, the home battery's
charge level and the weather forecast, so the panels' output goes into the car instead of being
throttled, without draining the home battery that other devices depend on.

- Talks to the car over **Bluetooth**, with no Tesla cloud account
  ([TeslaBleHttpProxy](https://github.com/wimaha/TeslaBleHttpProxy)).
- Reads solar and battery data from the inverters through
  [solar_power_metrics](https://github.com/home9464/solar_power_metrics) (any service returning the same JSON works).
- Uses the free [Open-Meteo](https://open-meteo.com) forecast, with no API key.
- Pure rules, no LLM. One Wall Connector shared by several cars: whichever car is plugged in is the one controlled.

```
solar_power_metrics ──HTTP──┐
Open-Meteo forecast ────────┤
                            ▼
   controller (rules, every 10 s) ──HTTP──► TeslaBleHttpProxy ──Bluetooth──► car
```

## How it decides

**Daytime: the car comes first.** Sun going straight into the car is more efficient than
sun → home battery → car, which loses about 20% in two conversions. So the car takes the solar surplus up to its
own maximum (`max_amps`), and the home battery ("bank") gets what the car can't use.

**The bank still reaches its sunset target.** Every tick the controller compares what the bank still
needs to reach the target by sunset with the forecast sun left today:

| Situation | What happens |
|---|---|
| The sun the car can't use (peak above the car's maximum) will fill the bank anyway | Car first |
| It won't, but there's enough sun in total | The bank also takes the needed fraction of the car's share |
| Barely enough sun for the bank | Bank first, the car gets what's left |
| Sunny day, and the peak will overflow into the bank by more than it needs | The bank lends that extra to the car now (up to `max_battery_to_car_kw`, never below `day_borrow_floor_soc`) |

The sunset target is `sunset_target_good_soc` (60%) when tomorrow is forecast good, otherwise
`sunset_target_soc` (90%). "Good" means daylight cloud ≤ 25% and enough forecast sun to cover the
house and refill most of the bank. The reason for each decision is shown in square brackets at the end of every log line.

**Hands-off window.** From `hands_off_from` to `hands_off_until` (default 18:00–10:00) the controller
never adjusts or stops a car, e.g. because the charger is on the grid at night. Set both to the
same time to control around the clock. The overnight rules (`night_max_amps`, morning floors) only
apply then.

**Safety limits** (always on while the controller is in control):

| Limit | Setting |
|---|---|
| The car never pulls the bank below this | `car_floor_soc` |
| House + car stay within the inverters' rating. With split-phase inverters, each leg is held to its share | `inverter_max_kw` |
| If an inverter is offline or the solar service is silent, charging stops | `metrics_stale_s` |
| A car that may be charging but doesn't answer over Bluetooth is sent a stop every minute | `Actuator._blind_stop` |
| A change made in the Tesla app is corrected on the next tick | `Actuator.step` |

**No panel details needed.** For every clock hour the controller records measured PV divided by
that hour's forecast sunlight. Each hour uses the median of its own last 7 measurements, kept for
60 days, so it follows the seasons and any shading pattern. Readings taken while the bank is nearly
full may be throttled, so they can only raise an hour's value. An hour never measured
(e.g. the longer days of spring) borrows the nearest measured hour. Forecasts are capped at `pv_peak_kw`.

**Near full,** the inverters throttle the panels to what the house, car and bank take. The
controller then raises the car 1 A at a time and keeps going while PV follows.

## Setup

1. `cp config.example.yaml config.yaml` and fill in the metrics URL, your VINs, your location
   (2 decimals is enough) and your battery, inverter and charger limits. Put your time zone in `.env`,
   e.g. `TZ=America/New_York`.
2. `docker compose up -d --build`
3. **Pair each car once.** Open <http://localhost:8080/dashboard>, generate a *Charging Manager* key, enter the
   VIN with the car awake, then tap your key card on the console. If the car says it's connected to
   the maximum number of Bluetooth devices, turn off Bluetooth on nearby phones for a minute.
   A Charging Manager key can only read data and control charging; it can't unlock or drive the car.
4. **Watch a sunny day in dry run:** `docker logs -f solar-charge-controller`. History is saved in
   `data/controller/history-*.csv`.
5. **Go live:** set `control.dry_run: false`, then `docker compose up -d --force-recreate controller`
   (needed after any change to `config.yaml`).

The containers restart on their own after a reboot or crash.

## Day-to-day

```bash
curl -s localhost:8090/status | jq          # reading, cars, plan, decision, learned profile
curl -X POST localhost:8090/mode/observe    # hands off (e.g. you want a full-speed charge from the app)
curl -X POST localhost:8090/mode/auto       # back to automatic
curl -X POST localhost:8090/replan          # re-run the hourly planner now
docker compose run --rm --no-deps controller python -m unittest discover -t . -s tests
```

Which Bluetooth name belongs to which car:
`python3 -c "import hashlib,sys; print('S'+hashlib.sha1(sys.argv[1].encode()).hexdigest()[:16]+'C')" YOURVIN`

## Notes

- Bluetooth range is short. If the car is often "not in range", move the PC, add a USB Bluetooth
  dongle on an extension cable, or run the proxy on a small computer near the charger.
- Software can't stop a car it can't reach. For a guaranteed cutoff, put the charger's circuit on a
  contactor driven by the inverter's battery-voltage dry contact, or by a relay the controller switches.
- Don't run anything else that changes the inverters' battery charge current or the car's charging
  current at the same time: the two would fight.
- The proxy's dashboard has no authentication, so it listens on `127.0.0.1` only.
