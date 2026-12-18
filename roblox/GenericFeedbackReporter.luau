--!strict
-- Generic Studio-only playtest telemetry & 60s event logger for any Roblox project.
-- Drop this Script into ServerScriptService (exits immediately outside Roblox Studio).
-- IMPORTANT: Uses http://localhost:34880 (Roblox Studio refuses 127.0.0.1).

local RunService = game:GetService("RunService")
if not RunService:IsStudio() then
	return
end

local HttpService = game:GetService("HttpService")
local LogService = game:GetService("LogService")
local Players = game:GetService("Players")
local ReplicatedStorage = game:GetService("ReplicatedStorage")

local ENDPOINT = "http://localhost:34880/telemetry"
local PUSH_INTERVAL = 1.0
local MAX_LOGS = 30
local EVENT_WINDOW_SEC = 60

local recentLogs: { string } = {}
local recentEvents: { { t: number, kind: string, detail: string } } = {}

local function pushEvent(kind: string, detail: string)
	local now = os.clock()
	table.insert(recentEvents, { t = math.floor(now * 10) / 10, kind = kind, detail = detail })
	local cutoff = now - EVENT_WINDOW_SEC
	while #recentEvents > 0 and recentEvents[1].t < cutoff do
		table.remove(recentEvents, 1)
	end
end

LogService.MessageOut:Connect(function(message: string, messageType: Enum.MessageType)
	table.insert(recentLogs, string.format("[%s] %s", messageType.Name, string.sub(message, 1, 240)))
	while #recentLogs > MAX_LOGS do
		table.remove(recentLogs, 1)
	end
end)

local function hookPlayer(player: Player)
	local function hookChar(char: Model)
		local hum = char:WaitForChild("Humanoid", 5) :: Humanoid?
		if not hum then
			return
		end
		local lastHp = hum.Health
		hum.HealthChanged:Connect(function(newHp: number)
			local delta = newHp - lastHp
			lastHp = newHp
			if delta <= -1 then
				pushEvent("damage_taken", string.format("%s %.0f HP (now %.0f/%.0f)", player.Name, delta, newHp, hum.MaxHealth))
			end
		end)
		hum.Died:Connect(function()
			pushEvent("player_died", player.Name .. " died")
		end)
	end
	if player.Character then
		task.spawn(hookChar, player.Character)
	end
	player.CharacterAdded:Connect(hookChar)
end

for _, p in ipairs(Players:GetPlayers()) do
	hookPlayer(p)
end
Players.PlayerAdded:Connect(hookPlayer)

local function buildSnapshot(): { [string]: any }
	local player = Players:GetPlayers()[1]
	local posStr: string? = nil
	local hpStr: string? = nil
	local playerAttrs: { [string]: any } = {}

	if player then
		for k, v in pairs(player:GetAttributes()) do
			if typeof(v) == "string" or typeof(v) == "number" or typeof(v) == "boolean" then
				playerAttrs[k] = v
			end
		end
		local char = player.Character
		if char then
			local hrp = char:FindFirstChild("HumanoidRootPart") :: BasePart?
			if hrp then
				local p = hrp.Position
				posStr = string.format("(%.1f, %.1f, %.1f)", p.X, p.Y, p.Z)
			end
			local hum = char:FindFirstChildOfClass("Humanoid")
			if hum then
				hpStr = string.format("%.0f/%.0f", hum.Health, hum.MaxHealth)
			end
		end
	end

	local rsAttrs: { [string]: any } = {}
	for k, v in pairs(ReplicatedStorage:GetAttributes()) do
		if typeof(v) == "string" or typeof(v) == "number" or typeof(v) == "boolean" then
			rsAttrs[k] = v
		end
	end

	return {
		place_id = game.PlaceId,
		Health = hpStr,
		Position = posStr,
		player_attributes = playerAttrs,
		replicated_attributes = rsAttrs,
		logs = recentLogs,
		recent_events = recentEvents,
	}
end

task.spawn(function()
	local backoff = PUSH_INTERVAL
	while true do
		local ok = pcall(function()
			local body = HttpService:JSONEncode(buildSnapshot())
			HttpService:PostAsync(ENDPOINT, body, Enum.HttpContentType.ApplicationJson)
		end)
		backoff = ok and PUSH_INTERVAL or math.min(5.0, backoff + 1.0)
		task.wait(backoff)
	end
end)
