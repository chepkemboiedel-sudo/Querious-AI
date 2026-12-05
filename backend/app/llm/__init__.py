"""LLM provider interface. The only package allowed to import a model SDK (H13).

``provider`` holds the interface and the one error type, ``gemini`` the interim provider
(OD-1), ``mock`` the scripted provider every test uses (AR-11). Nothing here imports
``app.pipeline``.
"""
