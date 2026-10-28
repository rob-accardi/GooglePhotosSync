"""Start the web server: python -m googlephotossync"""

from pathlib import Path

import uvicorn

HOST = "127.0.0.1"  # this computer only; the server opens Chrome windows here
PORT = 8000

if __name__ == "__main__":
    print(f"Open http://{HOST}:{PORT} in your browser")
    uvicorn.run(
        "googlephotossync.web:app",
        host=HOST,
        port=PORT,
        # restart when code changes; only watch the code, not data/ where Chrome writes
        reload=True,
        reload_dirs=[str(Path(__file__).parent)],
    )
