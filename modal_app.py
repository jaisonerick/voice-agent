"""Modal deployment for the voice agent — optimized for minimum latency."""

import modal

app = modal.App("voice-agent")

image = (
    modal.Image.debian_slim(python_version="3.13")
    .pip_install(
        "pipecat-ai[cartesia,deepgram,openai,runner,silero,websocket]>=0.0.105",
        "python-dotenv>=1.1.0",
    )
    .add_local_file("bot.py", "/app/bot.py")
    .add_local_file("instrumentation.py", "/app/instrumentation.py")
)


@app.function(
    image=image,
    secrets=[modal.Secret.from_name("voice-agent-secrets")],
    min_containers=1,
    timeout=3600,
    scaledown_window=300,
)
@modal.asgi_app()
def web():
    import sys

    sys.path.insert(0, "/app")

    from fastapi import FastAPI, Request, WebSocket
    from fastapi.middleware.cors import CORSMiddleware
    from fastapi.responses import PlainTextResponse
    from loguru import logger

    from pipecat.runner.types import WebSocketRunnerArguments

    from bot import bot as run_voice_bot  # import at startup, not per-request

    fastapi_app = FastAPI()
    fastapi_app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @fastapi_app.post("/")
    async def incoming_call(request: Request):
        host = request.headers.get("host", "")
        twiml = f"""<?xml version="1.0" encoding="UTF-8"?>
<Response>
  <Connect>
    <Stream url="wss://{host}/ws"></Stream>
  </Connect>
  <Pause length="120"/>
</Response>"""
        return PlainTextResponse(content=twiml, media_type="application/xml")

    @fastapi_app.websocket("/ws")
    async def websocket_endpoint(websocket: WebSocket):
        import time

        await websocket.accept()
        accept_time = time.monotonic()
        logger.info(f"WebSocket connection accepted at {time.time():.3f}")

        runner_args = WebSocketRunnerArguments(websocket=websocket)
        logger.info(
            f"Starting bot "
            f"(+{time.monotonic() - accept_time:.3f}s after accept)"
        )
        await run_voice_bot(runner_args)

    @fastapi_app.get("/")
    async def health():
        return {"status": "running"}

    return fastapi_app
