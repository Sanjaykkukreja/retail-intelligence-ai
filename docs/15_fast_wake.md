# Fast wake: why the app hung after sleeping, and the fix

## What went wrong

Streamlit Community Cloud (free) puts the app to sleep after about 12 hours without visitors, and it also restarts
the app's machine from time to time. Every restart starts from an **empty disk**: the demo files and the database
are gone. The app then rebuilt the whole Rs 25 Cr demo from scratch on the first visit. That took about two minutes
on a laptop, longer on Streamlit's small machines, and needed about 800 MB of memory, above the roughly 690 MB at
which Streamlit starts slowing an app down. So waking could take ten minutes or more, or never finish, and if the
visitor closed the tab the half-built data was thrown away and the next visit started again.

Pattern Lab never had this problem because its data lives in Supabase (outside the app), so a restart only reloads
code. Here the demo data was made inside the app on every start.

## The fix (8 Dec 2026)

- The demo is built **once**, compressed (22 MB) and kept on the repo's `demo-data` branch as
  `demo_bundle.tar.xz`: synthetic data only, no client data, no secrets.
- On start, the app downloads and unpacks it (a few seconds; about 290 MB of memory at peak, in about 30 seconds
  including the agents' first look, against about 810 MB and 2 to 10 minutes before).
- If the download fails (GitHub down, file missing), the app builds from scratch as before.
- Only one build at a time: a second visitor waits for the first instead of starting another.
- **Reset demo** uses the same copy, then reloads the database and clears the history.
- The download is checked against a fingerprint (`BUNDLE_SHA256` in `retail_intel/platform/demo_reset.py`); a
  corrupted or changed file is refused and the app builds from scratch instead.

Sleeping itself is not prevented: Streamlit still sleeps the free app after 12 hours without visitors, and
pinging it from a script does not count as a visit. The difference is that waking is now quick.

## When the demo generator changes: rebuild the copy

Anything under `retail_intel/synth/` or a change to the demo's size or dates needs a fresh copy, or the app keeps
showing the old demo. Claude does this as part of the build session; the steps are:

1. Build: `python -c "from retail_intel.platform import demo_reset; print(demo_reset.rebuild_data('/tmp/b/source','/tmp/b/truth','/tmp/b/glowbasket.db')['status'])"`
2. Pack: `cd /tmp/b && XZ_OPT="-6 -T0" tar -cJf /tmp/demo_bundle.tar.xz source truth glowbasket.db`
3. Fingerprint: `sha256sum /tmp/demo_bundle.tar.xz` and put it in `BUNDLE_SHA256`.
4. Replace `demo_bundle.tar.xz` on the `demo-data` branch (one commit; the branch never merges into main).
5. Push main with the new fingerprint. Push the copy first, so the app never sees a fingerprint whose file is not
   there yet (if it does, it just builds from scratch once).

## If it still does not wake

Open Manage app (bottom right) and look at the last lines of the log. "Waking up: loading the demo business"
followed by nothing means the download is stuck; a memory message means the machine ran out of memory. Send a
screenshot of the log.
