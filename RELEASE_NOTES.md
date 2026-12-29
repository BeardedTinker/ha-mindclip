## What's changed

- Added a **Refresh now** button to request a MindClip update between scheduled polls. Manual requests respect SwitchBot's rate-limit backoff.
- Charging, recording, uploading, and untransferred-file status stay available when SwitchBot omits the battery percentage or returns an invalid value.

The integration still displays `0%` when SwitchBot returns a valid numeric zero. This release does not correct a battery reading reported incorrectly by SwitchBot.

Install the update and restart Home Assistant to load the new integration code.

[Full changelog](https://github.com/BeardedTinker/ha-mindclip/compare/v0.7.0...v0.8.0)
