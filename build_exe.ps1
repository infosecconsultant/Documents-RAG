# Builds Documents-RAG.exe into this folder. Needs uv (https://docs.astral.sh/uv/).
#   .\build_exe.ps1
# The exe carries Python and every library with it. It keeps its index in a
# "data" folder next to itself.
Set-Location $PSScriptRoot

uv run pyinstaller launcher.py `
    --name Documents-RAG `
    --icon "$PSScriptRoot\docs_rag\static\icon.ico" `
    --onefile --windowed --noconfirm --clean --log-level WARN `
    --distpath . --workpath build --specpath build `
    --add-data "$PSScriptRoot\docs_rag\static;docs_rag\static" `
    --collect-submodules uvicorn `
    --collect-submodules docs_rag `
    --collect-data docx `
    --collect-data pptx `
    --collect-data sv_ttk `
    --exclude-module pytest --exclude-module IPython --exclude-module matplotlib

if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed" }
Get-Item .\Documents-RAG.exe | Select-Object Name, @{n = "MB"; e = { [math]::Round($_.Length / 1MB) } }
