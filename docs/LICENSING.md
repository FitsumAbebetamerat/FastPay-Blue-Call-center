# Commercial licensing checklist (8.4.7)

What FastCC ships and installs, under which licence, and how each item is checked. Run the server check with
`sudo infra/asterisk/install-asterisk.sh --license-check` (the build and every update run it too); the repository rules are
automated tests (`platform/tests/test_licensing.py`).

| Item | What is used | Licence / obligation | Check |
|---|---|---|---|
| Phone engine | Asterisk 24 LTS, built from source | GPL-2.0 (unchanged; source shipped in `infra/asterisk/source`) | build log, `--license-check` |
| System prompts (voicemail, queue, conference, digits, call refused, emergency…) | FastCC's own wording (`infra/asterisk/prompts/system_en.json`), spoken by espeak-ng on the phone server | Our text; espeak-ng (GPL-3.0) is run as a program and its audio output carries no licence obligation. **Replace with studio recordings for production quality** | manifest `/var/lib/asterisk/sounds/FASTPAY-SOUNDS-MANIFEST.txt` (SHA-256 of every file) |
| Asterisk core English prompts (Allison Smith) | **Not installed.** Removed on update if an older version installed them | (were CC BY-SA 3.0) | `--license-check` fails if present; build disables the sound categories |
| Hold music | `fastpay-calm.wav`, generated on the server (sox synthesis, no samples) | Our own | manifest |
| opsound hold music | **Not installed**; removed on update | (was CC BY-SA) | `--license-check` |
| IVR prompts | Flow texts per language; voice files generated where espeak-ng has a voice (English, French, Arabic, Amharic, Afaan Oromo, Swahili) | Our text | manifest; your studio files: list them in `/etc/fastpay-blue/sounds-licences.txt` |
| G.729 | Pass-through only (format/attribute modules). No transcoder | — | `--license-check` fails on `codec_g729*.so` |
| Opus | Negotiated and passed through (`res_format_attr_opus`). Phones offer G.722 and G.711 first, so calls never need Opus transcoding | — | `--license-check` fails on the closed-source `codec_opus.so`, `codec_silk.so`, `codec_siren*.so` |
| G.722, G.711 a-law/u-law | Asterisk built-in codecs | GPL-2.0 (Asterisk) | `--license-check` |
| Geolocation (emergency PIDF-LO) | Asterisk `res_geolocation` (built with libxslt) | GPL-2.0 / libxslt MIT | build |
| PDF fonts | Noto Sans, Noto Sans Ethiopic, Noto Sans Arabic (`platform/app/fonts`) | SIL OFL 1.1 (`OFL.txt` included) | repository |
| Interface font | Inter | SIL OFL 1.1 | repository |
| Excel / PDF exports | openpyxl (MIT), reportlab (BSD), arabic-reshaper (MIT), python-bidi (LGPL-3.0, used unmodified as a library) | notices kept; LGPL library replaceable by the user | requirements.txt |
| Browser phone | JsSIP | MIT (`jssip.LICENSE.txt`) | repository |
| Video calls and meetings (9.0) | LiveKit server 1.9.4 (downloaded by the installer, checksum pinned) and livekit-client 2.26.3 (`livekit-client.LICENSE.txt`) | Apache-2.0 | installer / repository |
| Relay for restrictive networks (9.0) | coturn (Ubuntu package) | BSD-3-Clause | installer |
| Translations | Draft translations written for FastCC | Our own; must be reviewed by native speakers before customer use | System settings › Languages |

Not checked automatically: carrier contracts, number portability and emergency-service registration (E911 address per DID
in the US/Canada, the carrier's emergency database elsewhere) are agreements with each carrier and regulator.
