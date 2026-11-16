"""Start the web server: python -m googlephotossync"""

import uvicorn

from .settings import SERVER_HOST, SERVER_PORT, SERVER_URL

if __name__ == "__main__":
    print(f"Open {SERVER_URL} in your browser")
    # one process, no reload on code changes: restart it by hand after changing code
    uvicorn.run("googlephotossync.web:app", host=SERVER_HOST, port=SERVER_PORT)
