"""Switchyard's evaluation engine.

A suite is a set of inputs, each with a reference answer or none. A run sends every input to
every model under test, through the gateway, grades the answers, and writes them as Parquet.
It runs as a Temporal workflow, so a worker that dies is replaced without paying again for
answers already given, and it stops starting new calls once its spending cap is reached.
"""
