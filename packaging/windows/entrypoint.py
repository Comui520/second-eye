"""PyInstaller entry point. Keep multiprocessing dispatch ahead of application imports."""

import multiprocessing

if __name__ == "__main__":
    multiprocessing.freeze_support()
    from goodprice.desktop import main

    raise SystemExit(main())
