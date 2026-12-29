"""Shared modules for wyoming-kanaria-stt, wyoming-haas-stt, and wyoming-chibi-tts.

This directory is kept intentionally free of eager heavy imports so services with
minimal dependencies (such as wyoming-chibi-tts) can import only the submodules
they need (e.g. `wyoming_ja_common.runtime`, `wyoming_ja_common.healthcheck`).
"""
