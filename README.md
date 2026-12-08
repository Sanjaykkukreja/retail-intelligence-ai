# Ready-built demo data

`demo_bundle.tar.xz` holds the synthetic GlowBasket demo (source files, truth file and the loaded SQLite database),
built by `retail_intel.platform.demo_reset.rebuild_data`. The app downloads it on start instead of building the
demo from scratch, so it wakes in seconds. Synthetic data only: no client data, no secrets.

Rebuild whenever the demo generator changes; see `docs/15_fast_wake.md` on the main branch.
