# Actions Micro AM8268N USB Display Protocol (1de1:f201)

Reverse-engineered from USBPcap captures of the vendor Windows app.
Firmware: `am_8268N_ezcast-usb_usbdisplay`, product `QuattroTx CT10`.

## Topology

One USB device per panel. Five interfaces each:

| if | class | endpoints | purpose |
|----|-------|-----------|---------|
| 0 | HID | 0x01 OUT / 0x81 IN, interrupt 64B | control, report ID 1 |
| 1 | HID | 0x02 OUT / 0x82 IN, interrupt 3x256B | video, report ID 2 |
| 2,3 | Audio | isochronous | speakers |
| 4 | Mass storage | bulk | the driver CD image |

## Report format

Fixed 4096-byte reports, zero padded.

```
off  size  field
0    1     report ID: 1 = control, 2 = video
1    4     BE32 payload length; non-zero = first report of a message
           or frame, zero = continuation
5    3     reserved (zero)
8    4     BE32 width   (video only, first report)
12   4     BE32 height  (video only, first report)
16   4080  payload
```

## Control channel — JSON-RPC 2.0, UTF-8

### Device -> host
- `notify-app-accessories-are-ready` — `res-width`, `res-height`, `fw-version`,
  `fw-ota-vendor`, `fw-device-id` (matches USB serial), `hdmi-port-number`
- `tx-data-updated` — `role`, `split-count`, `split-position`, `capability{...}`
- `heartbeat` — `session-id`
- `common.data_passthrough` id 101 — base64 EDID (258 bytes)
- results: `{"id":N,"result":{"res-width":1920,"res-height":1080},"jrpcSeq":M}`

### Host -> device
- `heartbeat` — `session-id` echoed from the device, ~1/s
- `app-launched` — `platform`, `platform-machine-name`, `product-type`,
  `res-width`, `res-height`  (request; device replies with result)
- `common.data_passthrough` id 103, size 1, data `AQ==`
- `notify-projection-started` / `notify-projection-stopped`
- `app_tx_mouse_coordinate` — `x`, `y`
- `app_tx_mouse_icon_change` — `cursor_base64_data` (PNG)

Cursor is composited by the panel: `separate_mouse_cursor_render: true`.

## Video channel — H.264

Constrained Baseline, level 4.2, yuv420p, 1920x1080, Annex-B start codes.
One access unit per message. Observed 892 frames, 16 B to 412 KB,
mean ~19.7 KB. SPS/PPS are resent periodically (4x in a 30 s capture).

Bandwidth ceiling is the USB 2.0 interrupt endpoint: 3x256 B per 125 us
microframe = ~6.1 MB/s per panel.

## EDID (decoded)

Manufacturer `RDK`, product 0x1400, EDID 1.3, 62x34 cm,
native 1920x1080 @ 148.50 MHz, monitor name "HDMI".
