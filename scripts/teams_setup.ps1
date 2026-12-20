<#
.SYNOPSIS
Prepares a Microsoft 365 tenant for PyInterviewBot. An administrator runs it.

.DESCRIPTION
Run the three steps in order, each as its own command: Microsoft's modules can
conflict when they share a session. Each step can be repeated.

  pwsh scripts/teams_setup.ps1 -Step Entra    -Organizer interviews@contoso.com
  pwsh scripts/teams_setup.ps1 -Step Exchange
  pwsh scripts/teams_setup.ps1 -Step Teams

Entra:    registers the app, approves three meeting permissions, makes a secret.
Exchange: lets the app use the organizer's mailbox, and no other, for calendar
          events and for sending mail.
Teams:    lets the app read the organizer's meetings.

It writes teams.json (no secrets) and teams.env (secrets) to -OutDir.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory)] [ValidateSet('Entra', 'Exchange', 'Teams')] [string] $Step,
    [string] $Organizer,
    [ValidatePattern('^[A-Za-z0-9_-]+$')] [string] $ConnectionId = 'main',
    [string] $AppName = 'PyInterviewBot',
    [ValidateRange(1, 24)] [int] $SecretMonths = 6,
    [string] $OutDir = '.'
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

$modules = @{
    Entra    = @('Microsoft.Graph.Authentication', 'Microsoft.Graph.Applications', 'Microsoft.Graph.Users')
    Exchange = @('ExchangeOnlineManagement')
    Teams    = @('MicrosoftTeams')
}
foreach ($name in $modules[$Step]) {
    if (-not (Get-Module -ListAvailable -Name $name)) {
        throw "Missing module. Run: Install-Module $name -Scope CurrentUser"
    }
    Import-Module $name
}

$connectionFile = Join-Path $OutDir 'teams.json'
$secretFile = Join-Path $OutDir 'teams.env'

function Confirm-Step([string] $What) {
    Write-Host $What
    if ((Read-Host 'Type yes to continue') -ne 'yes') { throw 'Stopped. Nothing was changed.' }
}

function New-Key {
    $bytes = [byte[]]::new(32)
    [System.Security.Cryptography.RandomNumberGenerator]::Fill($bytes)
    [Convert]::ToHexString($bytes).ToLower()
}

if ($Step -eq 'Entra') {
    if (-not $Organizer) { throw 'Give -Organizer, the mailbox that will own the interviews.' }
    foreach ($file in $connectionFile, $secretFile) {
        if (Test-Path $file) { throw "$file exists. Move it away first." }
    }
    $permissions = 'OnlineMeetings.Read.All', 'OnlineMeetingTranscript.Read.All', 'OnlineMeetingArtifact.Read.All'
    Connect-MgGraph -NoWelcome -Scopes 'Application.ReadWrite.All', 'AppRoleAssignment.ReadWrite.All', 'User.Read.All'
    $tenant = (Get-MgContext).TenantId
    $user = Get-MgUser -UserId $Organizer -Property Id, DisplayName, Mail, UserPrincipalName
    $apps = @(Get-MgApplication -Filter "displayName eq '$($AppName.Replace("'", "''"))'")
    if ($apps.Count -gt 1) { throw "Several apps are named '$AppName'. Choose another -AppName." }
    $verb = if ($apps.Count) { 'reuse' } else { 'register' }
    Confirm-Step "In tenant $tenant this will $verb the app '$AppName', approve $($permissions -join ', '), and add a secret for $SecretMonths months."

    $app = if ($apps.Count) { $apps[0] } else {
        New-MgApplication -DisplayName $AppName -SignInAudience 'AzureADMyOrg'
    }
    $principal = Get-MgServicePrincipal -Filter "appId eq '$($app.AppId)'"
    if (-not $principal) { $principal = New-MgServicePrincipal -AppId $app.AppId }
    $graph = Get-MgServicePrincipal -Filter "appId eq '00000003-0000-0000-c000-000000000000'"
    $granted = @(Get-MgServicePrincipalAppRoleAssignment -ServicePrincipalId $principal.Id -All | ForEach-Object AppRoleId)
    foreach ($permission in $permissions) {
        $role = $graph.AppRoles | Where-Object { $_.Value -eq $permission -and $_.AllowedMemberTypes -contains 'Application' }
        if (-not $role) { throw "Microsoft Graph has no application permission $permission." }
        if ($granted -notcontains $role.Id) {
            New-MgServicePrincipalAppRoleAssignment -ServicePrincipalId $principal.Id -BodyParameter @{
                PrincipalId = $principal.Id
                ResourceId  = $graph.Id
                AppRoleId   = $role.Id
            } | Out-Null
        }
    }
    $secret = Add-MgApplicationPassword -ApplicationId $app.Id -PasswordCredential @{
        DisplayName = 'PyInterviewBot gateway'
        EndDateTime = (Get-Date).ToUniversalTime().AddMonths($SecretMonths)
    }

    $prefix = 'TEAMS_' + $ConnectionId.ToUpper().Replace('-', '_')
    $connection = [ordered]@{
        id                     = $ConnectionId
        tenant_id              = $tenant
        client_id              = $app.AppId
        client_secret_env      = "${prefix}_SECRET"
        organizer_user_id      = $user.Id
        organizer_email        = if ($user.Mail) { $user.Mail } else { $user.UserPrincipalName }
        organizer_name         = $user.DisplayName
        gateway_api_key_env    = "${prefix}_GATEWAY_KEY"
        ai_service_api_key_env = "${prefix}_AI_KEY"
    }
    ConvertTo-Json -InputObject @($connection) | Set-Content $connectionFile
    # The file is empty and private before any secret goes in.
    New-Item -ItemType File $secretFile | Out-Null
    if (-not $IsWindows) { chmod 600 $secretFile }
    @(
        "TEAMS_CONNECTIONS_FILE=$((Resolve-Path $connectionFile).Path)"
        "${prefix}_SECRET='$($secret.SecretText)'"
        "${prefix}_GATEWAY_KEY=$(New-Key)"
        "${prefix}_AI_KEY="
    ) | Set-Content $secretFile
    Disconnect-MgGraph | Out-Null
    Write-Host "Wrote $connectionFile and $secretFile. Set ${prefix}_AI_KEY to an ai-service key."
    Write-Host "The secret expires $($secret.EndDateTime). Next: -Step Exchange"
    return
}

$connection = @(Get-Content $connectionFile -Raw | ConvertFrom-Json)[0]

if ($Step -eq 'Exchange') {
    # Entra's object ID of the service principal, not of the app registration.
    $principalId = Read-Host "Object ID of '$AppName' under Entra admin center > Enterprise applications"
    Connect-ExchangeOnline -ShowBanner:$false
    $mailbox = Get-Mailbox -Identity $connection.organizer_email
    Confirm-Step "This lets the app manage the calendar of $($mailbox.PrimarySmtpAddress) and send mail as it."
    if (-not (Get-ServicePrincipal | Where-Object AppId -eq $connection.client_id)) {
        New-ServicePrincipal -AppId $connection.client_id -ObjectId $principalId -DisplayName $AppName | Out-Null
    }
    $scope = "$AppName $($connection.id)"
    if (-not (Get-ManagementScope | Where-Object Name -eq $scope)) {
        New-ManagementScope -Name $scope -RecipientRestrictionFilter "PrimarySmtpAddress -eq '$($mailbox.PrimarySmtpAddress)'" | Out-Null
    }
    foreach ($role in 'Application Calendars.ReadWrite', 'Application Mail.Send') {
        $name = "$scope $($role.Split(' ')[1])"
        if (-not (Get-ManagementRoleAssignment | Where-Object Name -eq $name)) {
            New-ManagementRoleAssignment -Name $name -App $connection.client_id -Role $role -CustomResourceScope $scope | Out-Null
        }
    }
    Test-ServicePrincipalAuthorization -Identity $connection.client_id -Resource $mailbox.PrimarySmtpAddress |
        Format-Table RoleName, AllowedResourceScope, InScope
    Disconnect-ExchangeOnline -Confirm:$false
    Write-Host 'Changes can take up to 2 hours to apply. Next: -Step Teams'
    return
}

Connect-MicrosoftTeams | Out-Null
$policy = "$AppName-$($connection.id)"
Confirm-Step "This lets the app read online meetings organized by $($connection.organizer_email)."
if (-not (Get-CsApplicationAccessPolicy | Where-Object Identity -match "(^|:)$([regex]::Escape($policy))$")) {
    New-CsApplicationAccessPolicy -Identity $policy -AppIds $connection.client_id -Description 'PyInterviewBot interviews' | Out-Null
}
Grant-CsApplicationAccessPolicy -PolicyName $policy -Identity $connection.organizer_user_id
Disconnect-MicrosoftTeams
Write-Host 'Changes can take up to 30 minutes to apply. Next: run teams-check.'
