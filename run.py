import os

import uvicorn

if __name__ == "__main__":
    # Local runs stay on 127.0.0.1. The Docker image sets HOST=0.0.0.0,
    # otherwise the published port would lead nowhere.
    uvicorn.run(
        "app.main:app",
        host=os.getenv("HOST", "127.0.0.1"),
        port=int(os.getenv("PORT", "8000")),
        reload=False,
    )
