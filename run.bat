@echo off
echo ============================================================
echo  Zoom Transcriber
echo  Transcripts saved to: %USERPROFILE%\Documents\ZoomTranscripts
echo ============================================================
echo.

:: Options: --model large-v3-turbo (default), large-v3, medium...
python zoom_transcriber.py

pause
