# Raspberry Pi motor maintenance dashboard

Open the [live dashboard](http://192.168.137.90:8766/) from a device that can reach the Raspberry Pi on its private network. The [sensor collector](http://192.168.137.90:8765/) continues to handle dataset recording.

- Live cards show temperature, relative sound, DC current, acceleration magnitude, and the latest five-second vibration RMS.
- **Motor off** appears when the five-second DC current median is below +0.10 A, including negative sensor noise measured while stopped. The current card retains the measured sign. The monitor pauses health scoring and forecasts while off. Five consecutive windows at +0.10 A or higher confirm running current and start a fresh history. The confirmation prevents short current spikes seen in the stopped-motor recordings from starting the model. Normal, Warning, and Alert apply once running data can be scored.
- **Reconstruction score** starts in **Full run**. The recorded and projected intervals grow together from the first running-current window, including warm-up, up to 24 hours on each side. Fixed views range from 5 minutes to 24 hours. For example, **12 h** shows 12 hours of history and projects 12 hours ahead once that much history is available. Select a recorded point to see the projection available at that time, then choose **Follow live** to return.
- The dashed line and Warning and Alert estimates use a robust trend fitted to consecutive scores from the run, up to one day. For long series, the Pi uses medians from 36 time intervals to keep the trend calculation small. The range buttons change how far ahead to project this trend. Longer projections are more uncertain. The LSTM still scores measured data only. Warning requires two consecutive scores at or above 1.5. Alert requires three at or above 2.5.

The monitor collects approximately 90 seconds of history after confirming positive running current for its first score. Forecasts need a further minute of consecutive scores. The Pi keeps the most recent 24 hours of five-second Live readings in memory, even with the browser closed. Restarting the monitor clears this buffer. Stopping the motor or losing the feed pauses live estimates. A new run starts a fresh trend. Saved History and its CSV exports keep their original two-minute forecasts.

The INA219 uses I²C bus 1 at 0x40 and an R100 (0.1 ohm) shunt. Connect VCC, GND, SDA and SCL to physical pins 1, 6, 3 and 5 respectively with power disconnected. Verify the circuit can share ground and that peak current and transients are within the module ratings before wiring the fused DC supply positive through VIN+ then VIN− to the driver supply input. Stay below 26 V including spikes. Never connect the shunt across the supply.

Disconnect motor power and use **Set zero** on port 8766. Five stable windows set the offset in ina219-zero.json. The collector reads signed shunt voltage using smbus2 and publishes current_a_dc. Check positive current against a reference before relying on model scores.

## YOLO Live

Open [YOLO Live](http://192.168.137.90:8766/yolo) and choose **Start video** to preview either camera. Check that each USB device shows the intended view, especially after reconnecting cameras. Turn on **Detection** and confirm separately for each camera to enable its output. Preview alone leaves the outputs alone. No video is saved or included in sensor CSVs.

- **Restricted zone** uses ~/models/yolo11n.pt on /dev/video0. A person anywhere in the image requests a stop through BCM27 (header pin 13). The integrated worker claims the line on the first confirmed use and drives it LOW for stop and HIGH for no request. Verify polarity and manual restart with the motor power isolated before enabling it.
- **Worker PPE** uses ~/models/ppe-best.pt on /dev/video2. The original Camera Wall rule flags a person with an explicitly missing hardhat, mask or vest, or with no recognized gear. One detected item does not establish full compliance. The warning controls only the red LED on BCM17 (pin 11).
- Each viewer has a separate detection session. Outputs remain active while any session reports the corresponding condition. A negative result, disabling detection or leaving the page clears that viewer's request. Active requests expire after four seconds without updates. Browser polling, the video feed and the model can fail or lag. Use independent machine safeguards. A stop request does not verify physical motor state.

The on-demand worker imports ~/yolo-live/camera_wall.py in ~/yolo-env over a private Unix socket. It releases a camera when the last viewer leaves and exits after about 30 idle seconds. If Camera Wall is already running on 127.0.0.1:8502, the dashboard uses its video, GPIO configuration and output status. Use this HTTP dashboard only on a trusted private network. Anyone with dashboard access can view cameras and enable detection.

Run `~/yolo-env/bin/python -B -m unittest -v test_yolo` from ~/motor-monitor for the adapter and simulated-stream tests. They use no GPIO outputs.

## Full-rate recordings and model training

Use [Recording](http://192.168.137.90:8766/recording) to start, stop and download a CSV. The Pi keeps recording when the browser closes. The sensor collector on port 8765 owns the same recording session and stores files in ~/ds18b20-dashboard/datasets. Capture stops when free space drops below 512 MiB. Temperature, sound and current repeat while fresh. Missing readings are blank. Record at least three minutes with all sensors live and motor current above +0.10 A, preferably several longer sessions of known healthy operation.

During 800 Hz recording the ADXL345 runs at nominal 1600 Hz over SPI. The Pi selects distinct FIFO frames for 1.25 ms slots based on elapsed monotonic time between FIFO polls. Timestamps are estimated sample times, anchored to UTC at recording start. No rows are repeated to cover a shortage. Check the rate between first and last row, incomplete rows and FIFO warnings before using a recording. The accelerometer returns to nominal 800 Hz after capture. The two settings differ in bandwidth and resolution. Validate vibration features and thresholds against your motor under both conditions.

On [Training](http://192.168.137.90:8766/training), pick **New model** for fresh weights and normalization, or **Continue training** to fine-tune an existing model with its original scales. Select saved CSVs, enter a version name and epochs, and start. One background worker runs at a time and can be cancelled. Closing the page keeps the job running. Restarting the service interrupts a job. Completed versions appear in the library and download as NPZ. New runs save Adam state. Older exports have weights only, so their first update starts a new optimizer.

The worker streams CSVs individually through the same five-second FeatureStream as live monitoring. It waits for five running windows, rebuilds temperature history, then trains on sequences of 12 eligible windows. Sequences never cross files, stopped periods or unusable windows. At least two sequences are required. The objective is smooth L1 reconstruction loss. A lower training loss alone does not demonstrate fault detection. Check separate healthy and fault recordings and calibrate thresholds before deploying. New versions inherit thresholds from their template and are kept in ~/motor-monitor/models. Training leaves the active model unchanged.

### Choose the live model

Open [Training → Model library](http://192.168.137.90:8766/training#library), check the version ID and thresholds, and select **Use live**. Confirm the switch for all viewers. **Live** shows the active version and links back to the library. To switch back, choose **Use live** beside **Default model**.

The dashboard checks compatibility and runs a test prediction before switching. A switch clears the live chart and starts fresh scoring and forecast histories. The supplied models need 12 eligible five-second windows to score. CSV recording continues. Saved history stays available, and new history windows include the model identity and thresholds used at the time.

The service saves the selection in `models/active.json` and restores it at startup for the same default model path. If the selection is missing or unreadable, it uses the default export (`model.npz` or the path supplied with `--model`). The library keeps the default export under the stable file ID `live.npz`. Selecting a version leaves every NPZ intact.

Run `python3 -B -m unittest -v test_lab` in ~/motor-monitor to check the sampling clock, CSV recording, input validation, neural network gradients, training and resumption using temporary files.

## Removing files and cloud records

The Recording page deletes one closed CSV and its summary at a time. The Training page can delete versions created here. A job protects its inputs while it runs, and the original and live models are always protected. A deletion requires the separate code stored in ~/.config/motor-monitor/delete-code on the Pi. Use the dashboard on a trusted private network because this setup uses HTTP.

In History, select the UTC interval, expand **Delete cloud records** and choose **Preview cloud deletion**. Review the counts before entering the code. The preview covers the selected device only, with a maximum of 24 hours. Intervals with pending uploads are blocked. A changed selection requires a new preview. Removing cloud records leaves local CSVs and cached scores intact, so they may still appear in History. Older cloud-only sensor readings are lost permanently.

## Persistent history and training data

The archive records up to one real sensor frame per 10 ms interval after the monitor confirms the motor is running at +0.10 A or higher. It saves completed five-second windows with all sensors reporting. Raw frames below +0.10 A, windows with sensor gaps, and incomplete windows are skipped. Slower sensors carry their latest reading into each frame while that reading is fresh. The LSTM keeps its existing full-rate input. The archive saves model results and Warning/Alert forecasts from qualifying windows, including sensor data collected during model warm-up. The training export attaches the latest timestamped estimate to subsequent sample rows for up to five seconds.

The Pi commits compressed, five-second batches to SQLite at `~/.local/share/motor-monitor/history.sqlite3`. Supabase sync starts after each local commit and retries on a delay that grows during an outage. A batch stays queued until Supabase acknowledges it. Uploads use stable IDs, so a retry can safely repeat a batch. The **History** page shows the source and pending count. It shows the latest available model windows for a requested period, with a result limit. Select up to 15 minutes at a time to download raw training CSV data with the estimates.

The Supabase migration is `supabase/001_motor_history.sql`. The Pi reads its runtime settings from `~/.config/motor-monitor/supabase.env` (owner-only). It needs `SUPABASE_URL`, `SUPABASE_PUBLISHABLE_KEY`, `MOTOR_HISTORY_DEVICE`, and `MOTOR_HISTORY_DEVICE_TOKEN`. The token is generated on the Pi. Supabase stores its SHA-256 digest in the private devices table. The Pi can continue recording locally while hosted authentication, quota, or connectivity are unavailable.

## GPIO status outputs

The Pi service drives BCM GPIO14 (header pin 8) for Normal, GPIO15 (pin 10) for Warning, and GPIO17 (pin 11) exclusively for PPE violations. These three indicators are active high. Motor Alert remains visible on screen and leaves the red LED under PPE control. GPIO14 and GPIO15 clear during Alert, motor off, model warm-up or stale readings. The service starts with all three low and clears them on a clean stop. The restricted-zone relay uses a separate active-low line as described under YOLO Live.

## Installation and operation

The application is installed at `/home/ras/motor-monitor`. Its five-second feature pipeline and NumPy inference mirror the offline model. The collector hook copies full-rate samples to a loopback-only UDP port using a nonblocking socket. The original source is backed up at `/home/ras/ds18b20-dashboard/dashboard.py.before-motor-monitor`.

The legacy calibration installer is for the retired analog collector only.

The two user services can be checked or restarted from the Raspberry Pi.

```sh
systemctl --user status motor-sensor-collector.service motor-maintenance.service
journalctl --user -u motor-maintenance.service -n 30
systemctl --user restart motor-maintenance.service
```

Keep the collector alive while a dataset recording is active. Restarting the maintenance dashboard only resets the model history. If the Pi's address changes, update the listen address in `motor-maintenance.service` and reload the user services.

To refresh the default model, run `python pi_monitor/export_model.py` from the Windows project using its Python environment. Replace `/home/ras/motor-monitor/model.npz` with the new export and restart `motor-maintenance.service`. If a library version is active, select **Default model** to use the new export.
