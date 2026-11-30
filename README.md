# ✈️ Flarm-ogn-to-SBS

A powerful small and light utility that captures data from the **Flarm OGN (Open Glider Network)** and transforms it
into a Basestation
**SBS** stream, subsequently forwarding it to ADS-B servers such as readsb, dump1090-fa, or Virtual Radar Server.

> 📡 Running a server? Boost its data with this additional feed!

## 🌟 Features

- 🔄 Converts Flarm OGN data to the SBS format: `MSG,3` lines with the beacon's altitude in feet, ground speed in knots, track in degrees and vertical rate in feet per minute, as SBS readers (readsb, dump1090, VRS) expect.
- 🔗 Forwards the data to prevalent ADS-B servers.
- 🔍 Option to process only gliders, paragliders, etc., broadcasting a genuine ICAO code and filter data by location coordinates

## 🛠️ Installation

   Clone the repository:
   ```
   git clone https://github.com/flyitalyadsb/flarm-ogn-to-sbs.git
   cd flarm-ogn-to-sbs
   ```


## ⚙️ Configuration and Execution with Docker Compose

1. Navigate to your repository's directory.

2. Use Docker Compose to run the service:
   ```
   docker-compose up -d
   ```

3. If you need to make configuration changes, modify the `docker-compose.yml` file and restart the service:

   ```
   docker-compose down && docker-compose up -d
   ```
   
## ⚙️ Manual Execution

   If you prefer not to use Docker, you can run the application directly using Python. 
   
1. Navigate to your repository's directory.
2. Install the required dependencies:
   ```
   pip install -r requirements.txt
   ```
3. Execute the following command:
   ```
      python main.py --listen-on 3024 --only-messages-with-icao
   ```
   Adjust the configuration options as needed, these options are just an example.

## Script Options

Here's a breakdown of the available script options:

- `--host`: If used with `--listen-on`, specifies the address the utility binds to; otherwise, it's the address of readsb/vrs/dump1090-fa. Default is `localhost`.

- `--port`: Forwards (pushes) the SBS data to `--host` on this port. Default is 30003 when `--listen-on` is not given.

- `--listen-on`: Sets the utility to listen mode on the given port number. Useful if you want the utility to act as a server and wait for incoming connections (e.g. readsb's `--net-connector=<host>,<port>,sbs_in`). Without `--port`, it only serves; with both, it does both.

- `--client-buffer`: With `--listen-on`, how many bytes a client may fall behind before it is disconnected (default 262144). Each client is written to with non-blocking sends and has its own queue, so a slow or stuck client never holds up the others: once its queue would pass this limit it is dropped (logged as `Dropping client ...`) and can reconnect.

- `--only-messages-with-icao`: If set, the utility will only forward messages to readsb that contain an ICAO address.

- `--location-filter`: If used, the script will send only data within a radius from some coordinates (format: lat,long,radius)

- `--timezone`: Specifies the timezone for timestamping. Default is `Europe/Rome`.

- `--debug`: Enables detailed debug logging.

## 🔗 Useful Links

- [OGN](https://www.glidernet.org/)
- [readsb](https://github.com/wiedehopf/readsb)
- [dump1090-fa](https://github.com/flightaware/dump1090)
- [Virtual Radar Server](http://www.virtualradarserver.co.uk/)

## 🤝 Contributing

Want to contribute? **Your assistance would be invaluable!** Start by creating a Pull Request or opening an Issue.

---

> 🚀 Enhance your server's capabilities by integrating **Flarm-ogn-to-SBS**!

