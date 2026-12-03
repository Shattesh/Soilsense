# 🌱 Soilsense

A modular, ESP32-based soil moisture monitor that keeps your plants at their ideal moisture level automatically.

Each Soilsense unit measures the soil moisture of one pot, shows it live on a small OLED screen, and reports to a locally hosted web dashboard. You tell the dashboard which plant is in the pot, and Soilsense looks up that plant's ideal moisture level online and drives a water pump to hold it there. Add as many units as you have pots and monitor them all on a single page.

> College group project, BE 1st semester, CMR Institute of Technology, Bengaluru.

---

## Features

- **Live moisture readout** on a 1.3" OLED display on each unit
- **Per-plant targets**: the ideal moisture % is fetched from [OpenPlantbook](https://open.plantbook.io/) for the plant you choose
- **Automatic watering**: a pump signal turns on when the soil is drier than the target
- **Modular**: add multiple devices to one dashboard through a simple setup flow (connect device, specify plant)
- **Local dashboard**: device cards, current readings and moisture history, hosted on your own laptop (no cloud account needed)

## How it works

```
┌──────────────────┐   Wi-Fi (HTTP)   ┌───────────────────────┐
│  Soilsense unit  │ ───────────────► │  Soilsense server     │
│  ESP32 + sensor  │                  │  (runs on a laptop)   │
│  + OLED + pump   │ ◄─────────────── │  - SQLite database    │
└──────────────────┘   target level   │  - Web dashboard      │
                                      │  - OpenPlantbook API  │
                                      └───────────────────────┘
```

1. The ESP32 reads the soil moisture sensor and displays the value on the OLED.
2. It sends readings to the server over the local network.
3. The server stores them, serves the dashboard, and tells each device its target moisture level (looked up from OpenPlantbook based on the plant you picked).
4. The ESP32 switches the pump output on or off to hold the target.

> In the current prototype the pump signal is shown with an LED. A real pump driver is the next step.

## Hardware

| Part | Purpose |
|------|---------|
| ESP32 dev board | Brains and Wi-Fi |
| Soil moisture sensor (capacitive) | Measures moisture |
| 1.3" OLED display | Live moisture readout |
| LED (prototype) / water pump + driver (final) | Watering signal |
| 3D-printed enclosure | Houses the unit, with the probe out the bottom and the screen visible |

## Repository structure

```
Soilsense/
├── Soilsense_server/        # Python server + web dashboard
│   ├── requirements.txt     # Python dependencies
│   ├── config.example.json  # Config template (copy to config.json)
│   └── static/
│       └── index.html       # Dashboard frontend
└── soilsense_esp32/
    └── soilsense_esp32.ino  # ESP32 firmware (Arduino IDE)
```

## Getting started

### 1. Server

Requires Python 3.9+.

```bash
cd Soilsense_server
python -m venv venv
source venv/bin/activate        # Windows: venv\Scripts\activate
pip install -r requirements.txt
```

Create your config from the template and fill in your values (this file is git-ignored, so your keys stay private):

```bash
cp config.example.json config.json
```

Get a free API key from [OpenPlantbook](https://open.plantbook.io/) and add it to `config.json`.

Start the server:

```bash
python <server_file>.py          # TODO: replace with the actual entry file
```

Then open the dashboard at `http://<your-laptop-ip>:<port>` from any device on the same network.

### 2. ESP32 firmware

1. Install the [Arduino IDE](https://www.arduino.cc/en/software) and add ESP32 board support.
2. Install the required libraries (OLED display library, etc.) from the Library Manager. <!-- TODO: list the exact libraries from the .ino -->
3. Open `soilsense_esp32/soilsense_esp32.ino`.
4. Set your Wi-Fi name, password and the server's IP address at the top of the sketch.
5. Select your ESP32 board and port, then upload.

### 3. Add a device

1. Power the unit and make sure it's on the same network as the server.
2. Open the dashboard and start the setup flow.
3. Connect the device and choose the plant in the pot.
4. Soilsense fetches the ideal moisture level and starts monitoring.

\*## Roadmap

- [x] ESP32 unit reporting to the local server
- [x] Server and database working end to end
- [ ] Final dashboard: setup flow, device cards, history graphs
- [ ] OpenPlantbook integration for ideal moisture levels
- [ ] Real water pump with driver circuit
- [ ] Custom capacitive sensor (PCB probe)
- [ ] 3D-printed enclosure
*\
## Team

<!-- TODO: add teammate names -->
- Shattesh

## License

<!-- TODO: choose a license, e.g. MIT -->
