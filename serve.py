"""Entry point for MCP clients that start the server by file path (the hub runs stdio backends from its own state
folder, where `-m social_publisher` wouldn't be importable). Python puts this file's folder on sys.path."""
from social_publisher.server import mcp

if __name__ == "__main__":
    mcp.run(show_banner=False)
