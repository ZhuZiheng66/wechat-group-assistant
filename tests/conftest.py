"""Use a temporary data root even during collection of modules importing app."""
import tempfile
from pathlib import Path
import core

_collection_data = tempfile.TemporaryDirectory()
core.DATA = Path(_collection_data.name)
