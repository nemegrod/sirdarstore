"""Sirdarstore: a graph store on Oxigraph (pyoxigraph), with a derived graph
per data graph kept up to date by RDFS and OWL 2 RL rules.

Embedded:  Engine(Settings(...)).open()   then .query(), .update(), ...
As a service:  python -m sirdarstore serve --config sirdarstore.toml
"""

from .engine import Engine, Inference, Settings, StoreError, WriteRefused
from .reasoner import Reasoning, ReasoningError
from .update import UpdateRefused

__all__ = ["Engine", "Inference", "Reasoning", "ReasoningError", "Settings", "StoreError", "UpdateRefused",
           "WriteRefused"]
__version__ = "0.2.0"
