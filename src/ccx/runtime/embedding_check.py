"""Host-invoked check before ccx open refreshes an index. Not exposed as an MCP tool."""

import json

from ccx.runtime.state import embedding_change

if __name__ == "__main__":
    print(json.dumps({"change": embedding_change()}))
