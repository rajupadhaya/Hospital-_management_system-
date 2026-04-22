# run-hms.ps1
$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path

Write-Host "Project root: $ProjectRoot" -ForegroundColor Cyan

# Ensure frontend .env points to local backend
$envPath = Join-Path $ProjectRoot "frontend\.env"
if (Test-Path $envPath) {
    $envContent = Get-Content $envPath -Raw
    if ($envContent -match "REACT_APP_BACKEND_URL=") {
        $envContent = $envContent -replace "REACT_APP_BACKEND_URL=.*", "REACT_APP_BACKEND_URL=http://localhost:8001"
    } else {
        $envContent += "`nREACT_APP_BACKEND_URL=http://localhost:8001`n"
    }
    Set-Content -Path $envPath -Value $envContent -Encoding UTF8
    Write-Host "Updated frontend\.env backend URL." -ForegroundColor Green
}

# Try starting MongoDB service (if installed as Windows service)
try {
    $mongoService = Get-Service -Name "MongoDB" -ErrorAction SilentlyContinue
    if ($mongoService) {
        if ($mongoService.Status -ne "Running") {
            Start-Service MongoDB
            Write-Host "MongoDB service started." -ForegroundColor Green
        } else {
            Write-Host "MongoDB service already running." -ForegroundColor Yellow
        }
    } else {
        Write-Host "MongoDB service not found. If backend fails, start MongoDB manually." -ForegroundColor Yellow
    }
} catch {
    Write-Host "Could not start MongoDB automatically. Start it manually if needed." -ForegroundColor Yellow
}

# Start backend in new PowerShell window
$backendCmd = @"
cd "$ProjectRoot\backend"
py -m pip install -r requirements.txt
py -m uvicorn server:app --host 0.0.0.0 --port 8001 --reload
"@
Start-Process powershell -ArgumentList "-NoExit", "-Command", $backendCmd
Write-Host "Backend window started." -ForegroundColor Green

# Start frontend in new PowerShell window
$frontendCmd = @"
cd "$ProjectRoot\frontend"
if (-not (Get-Command yarn -ErrorAction SilentlyContinue)) { npm install -g yarn }
if (-not (Test-Path .\node_modules)) { yarn install }
yarn start
"@
Start-Process powershell -ArgumentList "-NoExit", "-Command", $frontendCmd
Write-Host "Frontend window started." -ForegroundColor Green

Start-Sleep -Seconds 5
Start-Process "http://localhost:3000"
Write-Host "Opening app at http://localhost:3000" -ForegroundColor Cyan