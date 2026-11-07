"""Start the web server: python -m googlephotossync"""

from pathlib import Path

import uvicorn

from .settings import SERVER_HOST, SERVER_PORT, SERVER_URL

if __name__ == "__main__":
    print(f"Open {SERVER_URL} in your browser")
    uvicorn.run(
        "googlephotossync.web:app",
        host=SERVER_HOST,
        port=SERVER_PORT,
        # restart when code changes; only watch the code, not data/ where Chrome writes
        reload=True,
        reload_dirs=[str(Path(__file__).parent)],
    )
