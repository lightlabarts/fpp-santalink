<?php // Static help; no secrets, commands or setting writes. ?>
<div class="container-fluid">
<h2>SantaLink setup and bench testing</h2>
<p>SantaLink observes the existing Santa conversation. UltraSkelly, ElevenLabs, microphone, lip sync, snowglobe and twinkle helpers retain their existing ownership.</p>
<h3>1. Prepare without changing the show</h3>
<p>Normal installation creates private, disabled plugin settings and installs only the plugin's silent <code>SantaLink-Welcome.mp4</code> fallback. It does not start playback, bind GPIO or enable a printer.</p>
<h3>2. Connect and identify BOCA</h3>
<p>Connect the printer's own power supply and USB to this Pi, and load the intended stock. Run <code>python3 commissioning.py</code> from the plugin directory for read-only USB identity. It opens no USB device and sends no bytes.</p>
<h3>3. Qualify a private printer profile</h3>
<p>Use <code>printer-profile.example.json</code> as a checklist, not a ready profile. Confirm serial/VID/PID, self-test firmware/DPI, stock dimensions and orientation, configured status mode, and presenter waiting/removal on this actual unit. Keep the completed profile under the plugin's private data directory; never commit it to GitHub.</p>
<p>Physical printing requires explicit <code>--bench-print</code> activation and the qualified profile. It cannot be enabled by a guest button or the ordinary proof API. Print, present, remove, disconnect, paper-out and restart tests must pass before public use.</p>
<h3>4. Qualify the screen separately</h3>
<p><code>playbackctl.py --config &lt;private playback.json&gt;</code> produces a read-only plan. Actual playback needs <code>--activate --data &lt;private plugin data&gt;</code> and explicit display/asset qualification. Use an otherwise idle background slot, the confirmed HDMI output and the configured server stream. The watchdog may replace only media it owns; it will not stop another owner's media.</p>
<h3>5. Assign the existing inputs</h3>
<p>FPP remains GPIO owner. At staging, assign <strong>SantaLink Button Arrival</strong> and <strong>SantaLink Letter Arrival</strong> to the existing debounced inputs. Busy inputs acknowledge anonymously; they cannot interrupt a family's conversation or approve a ticket.</p>
<h3>Output uncertainty</h3>
<p>A network acknowledgement or proof file is not a printed ticket. A printed acknowledgement is not presentation, and presentation is not removal. Unknown output survives restart and blocks retries. Inspect/reconcile an uncertain outcome; do not delete its queue to force a reprint.</p>
<p>Current hardware acceptance remains the operator's responsibility. The plugin ships disabled, with no automatic changes to existing Santa configuration.</p>
</div>
