@echo off
REM ======================================================================
REM  cad2step.bat - DXF/DWG/SAT-Datei(en) hierauf ziehen -> STEP daneben.
REM  cad2step.py muss im selben Ordner liegen.
REM  Fehlt Python, die Python-Pakete oder der ODA File Converter (fuer DWG),
REM  wird gefragt, ob es installiert werden soll.
REM ======================================================================
setlocal EnableDelayedExpansion
title CAD nach STEP

if not exist "%~dp0cad2step.py" (
  echo FEHLER: cad2step.py fehlt. Sie muss im selben Ordner liegen wie diese Datei:
  echo   %~dp0
  pause & exit /b 1
)
if "%~1"=="" (
  echo Bitte eine .dxf/.dwg/.sat-Datei auf cad2step.bat oder die Verknuepfung ziehen.
  pause & exit /b 1
)

REM --- 1. Python -------------------------------------------------------
call :find_python
if not defined PYEXE call :install_python
if not defined PYEXE (
  echo.
  echo Ohne Python kann nicht umgewandelt werden.
  pause & exit /b 1
)

REM --- 2. Python-Pakete (ezdxf, OpenCascade) ---------------------------
"%PYEXE%" -c "import ezdxf, OCP" >nul 2>nul
if errorlevel 1 call :install_packages
"%PYEXE%" -c "import ezdxf, OCP" >nul 2>nul
if errorlevel 1 (
  echo.
  echo Die benoetigten Python-Pakete fehlen - Umwandlung nicht moeglich.
  pause & exit /b 1
)

REM --- 3. ODA File Converter, nur wenn DWG dabei ist --------------------
set "NEED_ODA="
for %%F in (%*) do (
  if /I "%%~xF"==".dwg" set "NEED_ODA=1"
  if /I "%%~xF"==".dwl" set "NEED_ODA=1"
  if /I "%%~xF"==".dwl2" set "NEED_ODA=1"
)
if defined NEED_ODA call :check_oda

REM --- 4. Umwandeln ----------------------------------------------------
:loop
if "%~1"=="" goto end
echo.
"%PYEXE%" "%~dp0cad2step.py" "%~1"
shift
goto loop
:end
echo.
pause
exit /b 0


REM ======================================================================
REM  Unterprogramme
REM ======================================================================
:find_python
set "PYEXE="
REM Fuer Tests / Sonderfaelle: fester Python-Pfad
if defined CAD2STEP_PYTHON (
  call :try_python "%CAD2STEP_PYTHON%"
  exit /b 0
)
REM Bevorzugt ein Python, in dem die Pakete schon installiert sind
for %%P in ("%USERPROFILE%\miniconda3\python.exe" "%USERPROFILE%\anaconda3\python.exe") do (
  if not defined PYEXE call :try_python_with_pkgs %%P
)
for /D %%D in ("%LOCALAPPDATA%\Programs\Python\Python3*" "%ProgramFiles%\Python3*") do (
  if not defined PYEXE call :try_python_with_pkgs "%%~D\python.exe"
)
if defined PYEXE exit /b 0
REM Sonst irgendein funktionierendes Python
for %%P in ("%USERPROFILE%\miniconda3\python.exe" "%USERPROFILE%\anaconda3\python.exe") do (
  if not defined PYEXE call :try_python %%P
)
for /D %%D in ("%LOCALAPPDATA%\Programs\Python\Python3*" "%ProgramFiles%\Python3*") do (
  if not defined PYEXE call :try_python "%%~D\python.exe"
)
if not defined PYEXE (
  for /f "delims=" %%X in ('py -3 -c "import sys;print(sys.executable)" 2^>nul') do set "PYEXE=%%X"
)
if not defined PYEXE (
  for /f "delims=" %%X in ('python -c "import sys;print(sys.executable)" 2^>nul') do set "PYEXE=%%X"
)
exit /b 0

:try_python
if not exist "%~1" exit /b 0
"%~1" -c "import sys" >nul 2>nul && set "PYEXE=%~1"
exit /b 0

:try_python_with_pkgs
if not exist "%~1" exit /b 0
"%~1" -c "import ezdxf, OCP" >nul 2>nul && set "PYEXE=%~1"
exit /b 0

:install_python
echo.
echo Python ist nicht installiert - es wird fuer die Umwandlung benoetigt.
echo.
choice /C JN /M "Soll Python 3.12 jetzt installiert werden"
if errorlevel 2 exit /b 0
where winget >nul 2>nul
if errorlevel 1 (
  echo winget ist nicht verfuegbar. Die Python-Downloadseite wird geoeffnet.
  echo Bei der Installation "Add python.exe to PATH" anhaken,
  echo danach die Datei erneut auf die Verknuepfung ziehen.
  start "" "https://www.python.org/downloads/windows/"
  exit /b 0
)
echo Installiere Python 3.12 ueber winget ...
winget install --id Python.Python.3.12 -e --scope user --accept-package-agreements --accept-source-agreements
call :find_python
if defined PYEXE (echo Python installiert: !PYEXE!) else (echo Python-Installation fehlgeschlagen oder abgebrochen.)
exit /b 0

:install_packages
echo.
echo Es fehlen die Python-Pakete "ezdxf" und "cadquery-ocp" (OpenCascade).
echo Python: %PYEXE%
echo.
choice /C JN /M "Sollen die Pakete jetzt installiert werden (ca. 100 MB)"
if errorlevel 2 exit /b 0
"%PYEXE%" -m pip install --upgrade ezdxf cadquery-ocp
exit /b 0

:check_oda
call :find_oda
if defined ODA_EXE exit /b 0
echo.
echo DWG-Dateien brauchen den kostenlosen "ODA File Converter"
echo (Open Design Alliance, Freeware). Er ist nicht installiert.
echo.
choice /C JN /M "Soll der ODA File Converter jetzt installiert werden"
if errorlevel 2 (
  echo Nicht installiert. DWG-Dateien melden einen Fehler.
  echo Alternative: In ZWCAD "Speichern unter" als DXF und die DXF verwenden.
  exit /b 0
)
where winget >nul 2>nul
if errorlevel 1 (
  echo winget ist nicht verfuegbar. Download-Seite wird geoeffnet ...
  start "" "https://www.opendesign.com/guestfiles/oda_file_converter"
  echo Nach der Installation die Datei erneut auf die Verknuepfung ziehen.
  exit /b 0
)
echo Installiere ODA File Converter ueber winget ...
winget install --id ODA.ODAFileConverter -e --accept-package-agreements --accept-source-agreements
call :find_oda
if defined ODA_EXE (echo ODA File Converter installiert: !ODA_EXE!) else (echo Installation fehlgeschlagen oder abgebrochen.)
exit /b 0

:find_oda
set "ODA_EXE="
for /D %%D in ("%ProgramFiles%\ODA\ODAFileConverter*") do (
  if exist "%%~D\ODAFileConverter.exe" set "ODA_EXE=%%~D\ODAFileConverter.exe"
)
exit /b 0
