import asyncio
import uvicorn
import os
import argparse
import logging
from pathlib import Path
from contextlib import asynccontextmanager
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

# Import all the routers
from ophyd_websocket.routers.pv_socket import router as pv_socket_router
from ophyd_websocket.routers.camera_socket import router as camera_socket_router
from ophyd_websocket.routers.camera_shared_socket import router as camera_shared_socket_router
from ophyd_websocket.routers.tiff_socket import router as tiff_socket_router
from ophyd_websocket.routers.h5_socket import router as h5_socket_router
from ophyd_websocket.routers.h5_array_socket import router as h5_array_socket_router
from ophyd_websocket.routers.qs_console_socket import router as qs_console_socket_router
from ophyd_websocket.routers.core_api import router as core_api_router
from ophyd_websocket.routers.device_socket import router as device_socket_router

# Import device registry
from ophyd_websocket.device_registry import device_registry
from ophyd_websocket import auth

# Configure logging
_log_level = getattr(logging, os.getenv("OAS_LOG_LEVEL", "INFO").upper(), logging.INFO)
logging.basicConfig(
    level=_log_level,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    force=True,
)
logger = logging.getLogger(__name__)

def parse_arguments():
    """Parse command line arguments"""
    parser = argparse.ArgumentParser(description="Ophyd as a Service (OAS) - FastAPI Server")
    parser.add_argument(
        "--startup-dir",
        type=str,
        help="Startup directory path for initialization files",
        default=None
    )
    return parser.parse_args()

def log_environment_and_startup_info(startup_dir=None):
    """Log all relevant environment variables and startup information"""
    
    # Collect all OAS and related environment variables with proper defaults
    env_vars = {}
    
    # OAS specific variables with actual defaults
    env_vars["OAS_PORT"] = os.getenv("OAS_PORT", "8001")
    env_vars["OAS_HOST"] = os.getenv("OAS_HOST", "localhost")
    env_vars["OAS_REQUIRE_QSERVER"] = os.getenv("OAS_REQUIRE_QSERVER", "false")
    env_vars["OAS_ALLOWED_ORIGINS"] = os.getenv("OAS_ALLOWED_ORIGINS", "Not set")
    env_vars["OAS_STARTUP_DIR"] = os.getenv("OAS_STARTUP_DIR", "Not set")
    env_vars["OAS_LOG_LEVEL"] = os.getenv("OAS_LOG_LEVEL", "INFO")
    
    # Queue Server variables with defaults
    env_vars["QSERVER_HTTP_SERVER_HOST"] = os.getenv("QSERVER_HTTP_SERVER_HOST", "localhost")
    env_vars["QSERVER_HTTP_SERVER_PORT"] = os.getenv("QSERVER_HTTP_SERVER_PORT", "60610")
    # Never log the key itself.
    env_vars["QSERVER_HTTP_SERVER_SINGLE_USER_API_KEY"] = (
        "set (hidden)" if os.getenv("QSERVER_HTTP_SERVER_SINGLE_USER_API_KEY") else "not set (default 'test')"
    )
    
    # EPICS related variables (these typically don't have defaults)
    epics_vars = ["EPICS_CA_ADDR_LIST", "EPICS_CA_AUTO_ADDR_LIST", "EPICS_CA_MAX_ARRAY_BYTES"]
    for var in epics_vars:
        env_vars[var] = os.getenv(var, "Not set")
    
    # Define variable groups for organized display
    oas_vars = ["OAS_PORT", "OAS_HOST", "OAS_REQUIRE_QSERVER", "OAS_ALLOWED_ORIGINS", "OAS_STARTUP_DIR", "OAS_LOG_LEVEL"]
    qserver_vars = ["QSERVER_HTTP_SERVER_HOST", "QSERVER_HTTP_SERVER_PORT", "QSERVER_HTTP_SERVER_SINGLE_USER_API_KEY"]
    
    # Build startup information message
    startup_info = [
        "="*80,
        "OPHYD AS A SERVICE (OAS) - STARTUP INFORMATION",
        "="*80,
        f"Server Host: {env_vars['OAS_HOST']}",
        f"Server Port: {env_vars['OAS_PORT']}",
        "",
        "ENVIRONMENT VARIABLES:",
        "-" * 40,
    ]
    
    # Add OAS variables
    startup_info.append("OAS Configuration:")
    for var in oas_vars:
        startup_info.append(f"  {var}: {env_vars[var]}")
    
    startup_info.append("")
    startup_info.append("Queue Server Configuration:")
    for var in qserver_vars:
        startup_info.append(f"  {var}: {env_vars[var]}")
    
    startup_info.append("")
    startup_info.append("Authentication:")
    for line in auth.describe_config():
        startup_info.append(f"  {line}")

    startup_info.append("")
    startup_info.append("EPICS Configuration:")
    for var in epics_vars:
        startup_info.append(f"  {var}: {env_vars[var]}")
    
    # Add startup directory information
    if startup_dir:
        startup_info.extend([
            "",
            "STARTUP DIRECTORY:",
            "-" * 40,
            f"Startup Directory: {startup_dir}",
        ])
        
        # Check if directory exists and list contents
        startup_path = Path(startup_dir)
        if startup_path.exists() and startup_path.is_dir():
            startup_info.append(f"Directory Status: EXISTS")
            try:
                files = list(startup_path.glob("*"))
                if files:
                    startup_info.append("Directory Contents:")
                    for file in sorted(files):
                        startup_info.append(f"  - {file.name}")
                else:
                    startup_info.append("Directory is empty")
            except PermissionError:
                startup_info.append("Directory Status: Permission denied")
        else:
            startup_info.append(f"Directory Status: NOT FOUND")
    else:
        startup_info.extend([
            "",
            "STARTUP DIRECTORY:",
            "-" * 40,
            "Startup Directory: Not specified (use --startup-dir flag)",
        ])
    
    startup_info.extend([
        "",
        "SERVER ENDPOINTS:",
        "-" * 40,
        f"API Documentation: http://{env_vars['OAS_HOST']}:{env_vars['OAS_PORT']}/docs",
        f"WebSocket Info: http://{env_vars['OAS_HOST']}:{env_vars['OAS_PORT']}/websockets",
        f"Root Endpoint: http://{env_vars['OAS_HOST']}:{env_vars['OAS_PORT']}/",
        f"Device Registry: http://{env_vars['OAS_HOST']}:{env_vars['OAS_PORT']}/devices",
        f"Load Devices: http://{env_vars['OAS_HOST']}:{env_vars['OAS_PORT']}/load-devices",
        "",
        "DEVICE REGISTRY:",
        "-" * 40,
    ])
    
    # Add device registry information
    if startup_dir:
        startup_info.append(f"Startup Directory: {startup_dir}")
        startup_info.append("Device Loading: Manual (use POST /load-devices endpoint)")
        startup_info.append(f"Load Command: curl -X POST http://{env_vars['OAS_HOST']}:{env_vars['OAS_PORT']}/load-devices")
    else:
        startup_info.append("No startup directory specified - no devices will be loaded")
        startup_info.append("Use --startup-dir flag to enable device loading")
    
    startup_info.append("="*80)
    
    # Log everything as one big statement
    logger.info("\n".join(startup_info))

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Lifespan event handler for startup and shutdown"""
    # Startup - set startup directory from environment variable
    logger.info("[LIFESPAN] FastAPI startup event triggered")
    if auth.auth_enabled():
        logger.info("[LIFESPAN] API-key auth enabled; validating keys against %s", auth.qserver_url())
    else:
        logger.warning(
            "[LIFESPAN] AUTH DISABLED: anyone who can reach this server can read and write devices. "
            "Set OAS_AUTH_ENABLED=true to require Queue Server API keys."
        )
    
    # Get startup directory from environment variable set by main process
    startup_dir = os.getenv("OAS_STARTUP_DIR")
    logger.info(f"[LIFESPAN] OAS_STARTUP_DIR environment variable: {startup_dir}")
    
    if startup_dir:
        logger.info(f"[LIFESPAN] Setting startup directory in device registry: {startup_dir}")
        # Startup files are exec'd off the event loop: files that call
        # asyncio.run() (e.g. bcsophyd's generated startup files) fail if a
        # loop is already running in the current thread.
        await asyncio.to_thread(device_registry.set_startup_dir, startup_dir, auto_load=True)
        loaded_devices = device_registry.list_devices()
        logger.info(f"[LIFESPAN] Auto-loaded devices from startup directory: {loaded_devices}")
        if loaded_devices:
            logger.info(f"[LIFESPAN] Device names loaded: {', '.join(loaded_devices)}")
        else:
            logger.warning("[LIFESPAN] No devices were loaded from startup directory")
    else:
        logger.info("[LIFESPAN] No startup directory found in environment")
    
    # Verify the startup directory is properly set
    stored_dir = device_registry.get_startup_dir()
    logger.info(f"[LIFESPAN] Final startup directory in registry: {stored_dir}")
    logger.info("[LIFESPAN] Server startup complete; devices are loaded")
    
    yield
    
    # Shutdown (if needed)
    logger.info("[LIFESPAN] FastAPI shutdown: Cleaning up...")

# Create the main FastAPI application
app = FastAPI(
    title="Ophyd as a Service",
    description="Unified FastAPI server for Ophyd device control, area detector array streaming, and more.",
    version="1.0.0",
    lifespan=lifespan
)

# Get configuration from environment variables once
OAS_PORT = os.getenv("OAS_PORT", "8001")
OAS_HOST = os.getenv("OAS_HOST", "localhost")
BASE_WS_URL = f"ws://{OAS_HOST}:{OAS_PORT}"
BASE_HTTP_URL = f"http://{OAS_HOST}:{OAS_PORT}"

# Parse additional CORS origins from environment variable
def parse_allowed_origins():
    """Parse OAS_ALLOWED_ORIGINS environment variable"""
    return auth.parse_allowed_origins()

# Configure CORS
origins = [
    "http://localhost.tiangolo.com",
    "https://localhost.tiangolo.com", 
    "http://localhost",
    "http://localhost:8080",
    "http://localhost:3000",
    "http://localhost:5173",
    "*"
]

# Add custom origins from environment variable
custom_origins = parse_allowed_origins()
if custom_origins:
    origins.extend(custom_origins)
    logger.info(f"Added custom CORS origins: {custom_origins}")

app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Include all routers with appropriate prefixes and tags
app.include_router(pv_socket_router, prefix="/api/v1", tags=["PV WebSocket"])
app.include_router(camera_socket_router, prefix="/api/v1", tags=["Camera Streaming"])
app.include_router(camera_shared_socket_router, prefix="/api/v1", tags=["Camera Streaming"])
app.include_router(tiff_socket_router, prefix="/api/v1", tags=["Camera Streaming"])
app.include_router(h5_socket_router, prefix="/api/v1", tags=["Camera Streaming"])
app.include_router(h5_array_socket_router, prefix="/api/v1", tags=["Camera Streaming"])
app.include_router(qs_console_socket_router, prefix="/api/v1", tags=["Queue Server"])
app.include_router(device_socket_router, prefix="/api/v1", tags=["Device WebSocket"])
app.include_router(core_api_router, prefix="/api/v1")

# WebSocket info endpoint
@app.get("/api/v1/websockets", tags=["WebSocket Info"])
def list_websockets():
    """List all available WebSocket endpoints with connection details"""
    return {
        "websockets": {
            "pv_socket": {
                "endpoint": "/api/v1/pv-socket",
                "description": "Real-time EPICS PV control and monitoring",
                "example_url": f"{BASE_WS_URL}/api/v1/pv-socket",
                "actions": ["subscribe", "unsubscribe", "refresh", "subscribeSafely", "subscribeReadOnly", "set"],
                "example_messages": {
                    "subscribe_example": {"action": "subscribe", "pv": "IOC:m1"},
                    "set_example": {"action": "set", "pv": "IOC:m1", "value": 10, "timeout": 1}
                }
            },
            "device_socket": {
                "endpoint": "/api/v1/device-socket",
                "description": "Real-time ophyd device control and monitoring",
                "example_url": f"{BASE_WS_URL}/api/v1/device-socket",
                "actions": ["subscribe", "unsubscribe", "refresh", "subscribeSafely", "subscribeReadOnly", "set"]
            },
            "camera_socket": {
                "endpoint": "/api/v1/camera-socket",
                "description": "Live image streaming from EPCIS area detectors",
                "example_url": f"{BASE_WS_URL}/api/v1/camera-socket",
                "format": "Base64 encoded JPEG images"
            },
            "camera_socket_shared": {
                "endpoint": "/api/v1/camera-socket-shared",
                "description": "Live image streaming with shared decode/compress workers keyed by camera args. "
                               "With ?device=<name>, streams a registry camera (a device with an async "
                               "get_jpeg(), or an ophyd-async SignalR of numpy arrays) polled at "
                               "OAS_CAMERA_POLL_FPS (default 2, max 10), one poll shared by every client",
                "example_url": f"{BASE_WS_URL}/api/v1/camera-socket-shared",
                "example_device_url": f"{BASE_WS_URL}/api/v1/camera-socket-shared?device=ccd_camera",
                "format": "Binary JPEG images"
            },
            "tiff_socket": {
                "endpoint": "/api/v1/tiff-socket",
                "description": "Streams a detector's most recently saved TIFF file, re-decoded whenever "
                               "<prefix>:TIFF1:FullFileName_RBV changes",
                "example_url": f"{BASE_WS_URL}/api/v1/tiff-socket",
                "format": "Binary JPEG images",
                "example_messages": {
                    "init_example": {"prefix": "SIMTIFF1"},
                    "toggle_log_example": {"toggleLogNormalization": True}
                }
            },
            "h5_socket": {
                "endpoint": "/api/v1/h5-socket",
                "description": "Streams the newest frame of a detector's HDF5 file, re-read whenever "
                               "<prefix>:HDF1:FullFileName_RBV or NumCaptured_RBV changes. One shared "
                               "decode per detector, however many clients subscribe",
                "example_url": f"{BASE_WS_URL}/api/v1/h5-socket",
                "format": "Binary JPEG images",
                "example_messages": {
                    "init_prefix_example": {"prefix": "SIMHDF1"},
                    "init_pv_example": {"pv": "SIMHDF1:HDF1:FullFileName_RBV"},
                    "init_full_example": {"prefix": "SIMHDF1", "plugin": "HDF1", "dataset": "/entry/data/data"},
                    "toggle_log_example": {"toggleLogNormalization": True}
                }
            },
            "h5_array_socket": {
                "endpoint": "/api/v1/h5-array-socket",
                "description": "Like h5-socket, but each frame is sent as its raw pixel values for "
                               "numeric plotting: one binary message per frame, a uint32 little-endian "
                               "header length, a JSON header {version, width, height, dtype, sourceWidth, "
                               "sourceHeight, binFactor}, then row-major little-endian pixels. Frames "
                               "larger than maxDimension (64-4096, default 1024) are mean-binned to "
                               "float32; each client gets at most maxFps (0.5-10, default 5) frames/s, "
                               "always the newest. Text messages: {error} before a close, {frameError} "
                               "when a frame can't be sent (e.g. RGB) with the socket left open",
                "example_url": f"{BASE_WS_URL}/api/v1/h5-array-socket",
                "format": "Binary: header length + JSON header + raw numeric pixels",
                "example_messages": {
                    "init_pv_example": {"pv": "13SIM1:HDF1:FullFileName_RBV"},
                    "init_full_example": {"prefix": "13SIM1", "plugin": "HDF1", "dataset": "/entry/data/data",
                                          "maxDimension": 1024, "maxFps": 5}
                }
            },
            "qs_console_socket": {
                "endpoint": "/api/v1/qs-console-socket",
                "description": "Queue server console output",
                "example_url": f"{BASE_WS_URL}/api/v1/qs-console-socket",
                "protocol": "ZMQ bridge to WebSocket"
            },
        },
        "authentication": {
            "description": "When OAS_AUTH_ENABLED=true, every socket's first message must be "
                           "{\"action\": \"auth\", \"api_key\": \"<Queue Server API key>\"}; the server replies "
                           "{\"action\": \"auth\", \"ok\": true, \"permissions\": {...}} or closes with 1008 "
                           "(invalid/insufficient) or 1013 (auth service unavailable). REST calls send "
                           "'Authorization: ApiKey <key>'. Clients may always send the auth message; with "
                           "auth disabled it is simply acknowledged.",
            "enabled": auth.auth_enabled(),
            "example_messages": {"auth_example": {"action": "auth", "api_key": "<Queue Server API key>"}},
        },
        "connection_info": {
            "protocol": "WebSocket",
            "base_url": BASE_WS_URL,
            "test_tools": [
                f"Browser console (new WebSocket('{BASE_WS_URL}/api/v1/ophydSocket'))",
                "wscat (npm install -g wscat)",
                "WebSocket test clients",
                "curl --include --no-buffer --header 'Connection: Upgrade' --header 'Upgrade: websocket'"
            ]
        }
    }

# Override the root endpoint to provide API information
@app.get("/", tags=["Root"])
def read_root():
    return {
        "message": "Ophyd WebSocket Server",
        "version": "1.0.0",
        "api_docs": f"{BASE_HTTP_URL}/docs",
        "websocket_info": f"{BASE_HTTP_URL}/websockets",
        "endpoints": {
            "websockets": {
                "pv_socket": f"{BASE_WS_URL}/api/v1/pv-socket",
                "camera_socket": f"{BASE_WS_URL}/api/v1/camera-socket",
                "camera_socket_shared": f"{BASE_WS_URL}/api/v1/camera-socket-shared",
                "tiff_socket": f"{BASE_WS_URL}/api/v1/tiff-socket",
                "h5_socket": f"{BASE_WS_URL}/api/v1/h5-socket",
                "h5_array_socket": f"{BASE_WS_URL}/api/v1/h5-array-socket",
                "qs_console_socket": f"{BASE_WS_URL}/api/v1/qs-console-socket",
                "device_socket": f"{BASE_WS_URL}/api/v1/device-socket"
            },
            "rest_api": {
                "devices": f"{BASE_HTTP_URL}/api/v1/devices",
                "websocket_info": f"{BASE_HTTP_URL}/api/v1/websockets",
                "docs": f"{BASE_HTTP_URL}/api/v1/docs",
                "openapi": f"{BASE_HTTP_URL}/api/v1/openapi.json"
            }
        },
        "description": "This server provides WebSocket endpoints for EPICS PV monitoring, camera streaming, queue server communication, and REST API endpoints for device management."
    }

def main():
    args = parse_arguments()

    logger.info(f"[SERVER] Parsed startup directory argument: {args.startup_dir}")

    if args.startup_dir:
        logger.info(f"[SERVER] Setting OAS_STARTUP_DIR environment variable: {args.startup_dir}")
        os.environ["OAS_STARTUP_DIR"] = args.startup_dir
    else:
        logger.info("[SERVER] No startup directory provided")

    port = int(OAS_PORT)
    host = os.getenv("OAS_HOST", "0.0.0.0")

    log_environment_and_startup_info(args.startup_dir)

    # No permessage-deflate: frames are large, noisy and barely compress, and deflating them
    # runs on the event loop (about 0.28 s per 4 MB detector frame), stalling every socket.
    uvicorn.run("ophyd_websocket.server:app", host=host, port=port, ws_per_message_deflate=False)


if __name__ == "__main__":
    main()