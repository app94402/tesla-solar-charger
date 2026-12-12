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

The sunset target is `sunset_target_soc` (80%). `sunset_target_good_soc` (also 80%) replaces it when tomorrow is forecast good;
lower it to give the car more sun on days before a clear one. "Good" means daylight cloud ≤ 25% and enough forecast sun to cover the
house and refill most of the bank. The reason for each decision is shown in square brackets at the end of every log line.

**Hands-off window.** From `hands_off_from` to `hands_off_until` (default 18:00–10:00) the controller
never adjusts or stops a car, e.g. because the charger is on the grid at night. Set both to the
same time to control around the clock. The overnight rules (`night_max_amps`, morning floors) only
apply then.

**Grid charger.** A car on the grid charger is never adjusted, stopped or started. The inverters'
output includes everything the car draws from them, so a car that reports drawing more than the
inverters put out (by `grid_margin_kw`, for `grid_detect_s`) must be on the grid. The controller then
leaves that car alone until it's unplugged, or until it draws within the inverters' output again for
`grid_detect_s`. Its power doesn't count against the solar budget, and the solar charger stays
available to the other car. A report taken within 20 s of the controller's own command is never
used for this test, because the car may not have changed its current yet.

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

## Running the app

### Requirements

- A Linux machine within Bluetooth range of where the car charges (about 10 m, few walls), with a
  Bluetooth adapter and BlueZ (`bluetoothd` running). A Raspberry Pi works.
- Docker Engine with the Compose plugin (`docker compose version` should work). To run Docker
  without `sudo`: `sudo usermod -aG docker $USER`, then log out and back in.
- A solar metrics service the machine can reach over HTTP (see `solar.url`).
- Ports `8080` (Bluetooth proxy) and `8090` (controller status) free on `127.0.0.1`.

### First start

```bash
git clone https://github.com/app94402/tesla-solar-charger.git
cd tesla-solar-charger
cp config.example.yaml config.yaml      # then edit it (see below)
echo "TZ=America/New_York" > .env       # your time zone
docker compose up -d --build            # starts the Bluetooth proxy and the controller
docker compose ps                       # both should show "Up"
```

In `config.yaml`, fill in at least:
- `solar.url`: your metrics service.
- `tesla.vehicles`: a name and VIN per car (delete the second entry if you have one car).
- `site.latitude` / `site.longitude`: your location for the forecast (2 decimals is enough).
- `limits`: your bank size and charge rate, inverter rating and car/charger amps.

Leave `control.dry_run: true` for now: the controller then only logs what it would do.

### Pair each car (once per car)

1. Open <http://localhost:8080/dashboard> on the machine and generate a **Charging Manager** key.
   It can only read data and control charging; it can't unlock or drive the car.
2. Wake the car (open a door or the Tesla app), enter its VIN and send the key.
3. Within about 30 seconds, tap your key card on the card reader behind the cupholders. The key
   shows up in the car under **Controls → Locks**.

If the request fails with "already connected to the maximum number of BLE devices", turn off
Bluetooth on nearby phones for a minute and send it again.

### Watch, then go live

```bash
docker logs -f solar-charge-controller  # one line every 10 s: PV, load, bank %, cars, target amps, reason
```

Each car should appear as e.g. `[car_1 Charging 45%/80% 16A]` rather than `asleep`. Once the
decisions look right over a sunny day, set `control.dry_run: false` in `config.yaml` and apply it:

```bash
docker compose up -d --force-recreate controller   # needed after every config.yaml change
```

The containers start on boot and restart after a crash (`restart: unless-stopped`), as long as
Docker itself starts on boot (`sudo systemctl enable docker`).

### Everyday commands

```bash
docker compose ps                                   # are both containers up?
docker logs -f solar-charge-controller              # live decisions
docker logs --since 1h tesla-ble-proxy              # Bluetooth errors
docker compose restart controller                   # restart the controller only
docker compose down                                 # stop everything (charging is left as it is)
docker compose up -d                                # start again

curl -s localhost:8090/status | jq                  # reading, cars, plan, decision, learned profile
curl -X POST localhost:8090/mode/observe            # hands off, e.g. for a full-speed charge from the app
curl -X POST localhost:8090/mode/auto               # back to automatic
curl -X POST localhost:8090/replan                  # re-run the hourly planner now
```

History is saved in `data/controller/history-YYYY-MM-DD.csv`, and the learned solar profile in
`data/controller/state.json`.

### Updating

```bash
git pull
docker compose up -d --build            # rebuilds the controller; config.yaml and data/ are kept
```

### Tests

```bash
docker compose run --rm --no-deps controller python -m unittest discover -t . -s tests
```

### Running the controller without Docker (development)

The Bluetooth proxy still runs in Docker; only the controller runs from source. Use a copy of the
config with `control.dry_run: true` and a local data folder:

```bash
docker compose up -d tesla-ble-proxy
cd controller
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
sed -e 's|^data_dir: .*|data_dir: ./dev-data|' -e 's|dry_run: false|dry_run: true|' ../config.yaml > dev-config.yaml
CONFIG=dev-config.yaml python -m app.main
python -m unittest discover -t . -s tests
```

Stop the Docker controller first (`docker compose stop controller`) so the two don't both send
commands to the car.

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
