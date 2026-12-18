--!strict
-- Universal Roblox Studio Plugin: Feedback Bridge
-- Installed once to %LOCALAPPDATA%\Roblox\Plugins\FeedbackBridge.lua
-- Works automatically across ALL Roblox Studio places without touching game scripts:
--   1. Streams live playtest state, logs (last 30), and events (last 60s) to http://localhost:34880
--   2. Pauses / resumes Studio simulation (RunService:Pause / RunService:Run) when you open the
--      Quick Note + Circle box in the Playtest Feedback Recorder.
--
-- IMPORTANT: Always uses http://localhost:34880 (Roblox Studio refuses 127.0.0.1).

local HttpService = game:GetService("HttpService")
local LogService = game:GetService("LogService")
local Players = game:GetService("Players")
local ReplicatedStorage = game:GetService("ReplicatedStorage")
local RunService = game:GetService("RunService")

if not RunService:IsStudio() then
	return
end

local BASE_URL = "http://localhost:34880"
local MAX_LOGS = 30
local EVENT_WINDOW_SEC = 60

-- Toolbar toggle in Edit mode (and visible in Plugins tab)
local enabled = true
local saved = plugin:GetSetting("FeedbackBridgeEnabled")
if typeof(saved) == "boolean" then
	enabled = saved
end

if RunService:IsEdit() then
	local toolbar = plugin:CreateToolbar("Feedback Recorder")
	local toggleBtn = toolbar:CreateButton(
		"FeedbackBridge",
		"Connect playtests to Playtest Feedback Recorder (telemetry + auto-pause)",
		"rbxassetid://4458901886"
	)
	toggleBtn.ClickableWhenViewportHidden = true
	toggleBtn:SetActive(enabled)

	toggleBtn.Click:Connect(function()
		enabled = not enabled
		plugin:SetSetting("FeedbackBridgeEnabled", enabled)
		toggleBtn:SetActive(enabled)
		print(string.format("[FeedbackBridge] %s", enabled and "ENABLED" or "DISABLED"))
	end)
	-- Edit DataModel does not run the playtest simulation; Server DataModel handles telemetry + pause
	return
end

-- Only run telemetry & simulation pause/resume in the playtest Server DataModel
if not RunService:IsServer() then
	return
end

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

-- Watch common journey/game attributes automatically (works for WANDERJAHRE + any other game)
local function watchAttr(name: string, eventKind: string)
	ReplicatedStorage:GetAttributeChangedSignal(name):Connect(function()
		local val = ReplicatedStorage:GetAttribute(name)
		pushEvent(eventKind, string.format("%s = %s", name, tostring(val)))
	end)
end

watchAttr("JourneyStop", "stop_changed")
watchAttr("JourneyYears", "years_changed")
watchAttr("StopGoal", "goal_changed")
watchAttr("Goal", "goal_changed")
watchAttr("Banner", "banner_shown")

local function hookPlayer(player: Player)
	player:GetAttributeChangedSignal("Area"):Connect(function()
		pushEvent("area_changed", string.format("%s -> %s", player.Name, tostring(player:GetAttribute("Area"))))
	end)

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
				pushEvent(
					"damage_taken",
					string.format("%s %.0f HP (now %.0f/%.0f)", player.Name, delta, newHp, hum.MaxHealth)
				)
			end
		end)
		hum.Died:Connect(function()
			local stop = tostring(ReplicatedStorage:GetAttribute("JourneyStop") or "?")
			local area = tostring(player:GetAttribute("Area") or "?")
			pushEvent("player_died", string.format("%s died at stop=%s area=%s", player.Name, stop, area))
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

local function readGoalText(player: Player?): string?
	for _, attrName in ipairs({ "StopGoal", "Goal", "JourneyGoal", "Objective" }) do
		local v = ReplicatedStorage:GetAttribute(attrName)
		if typeof(v) == "string" and v ~= "" then
			return v
		end
	end
	if player then
		local pgui = player:FindFirstChildOfClass("PlayerGui")
		if pgui then
			for _, inst in ipairs(pgui:GetDescendants()) do
				if inst:IsA("TextLabel") and inst.Visible then
					local lname = string.lower(inst.Name)
					if string.find(lname, "goal", 1, true) or string.find(lname, "objective", 1, true) then
						if inst.Text ~= "" then
							return inst.Text
						end
					end
				end
			end
		end
	end
	return nil
end

local function scalarAttributes(inst: Instance): { [string]: any }
	local out: { [string]: any } = {}
	for k, v in pairs(inst:GetAttributes()) do
		if typeof(v) == "string" or typeof(v) == "number" or typeof(v) == "boolean" then
			out[k] = v
		end
	end
	return out
end

local function buildSnapshot(): { [string]: any }
	local player = Players:GetPlayers()[1]
	local posStr: string? = nil
	local hpStr: string? = nil
	local area: any = nil
	local playerClass: any = nil
	local playerAttrs: { [string]: any } = {}

	if player then
		area = player:GetAttribute("Area")
		playerClass = player:GetAttribute("Class") or player:GetAttribute("Role") or player:GetAttribute("Job")
		playerAttrs = scalarAttributes(player)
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

	local cutoff = os.clock() - EVENT_WINDOW_SEC
	while #recentEvents > 0 and recentEvents[1].t < cutoff do
		table.remove(recentEvents, 1)
	end

	return {
		place_id = game.PlaceId,
		place_name = game.Name,
		JourneyStop = ReplicatedStorage:GetAttribute("JourneyStop"),
		JourneyYears = ReplicatedStorage:GetAttribute("JourneyYears"),
		Area = area,
		Class = playerClass,
		Health = hpStr,
		Position = posStr,
		Goal = readGoalText(player),
		player_attributes = playerAttrs,
		replicated_attributes = scalarAttributes(ReplicatedStorage),
		logs = recentLogs,
		recent_events = recentEvents,
	}
end

local function postAck(stateStr: string)
	pcall(function()
		HttpService:PostAsync(
			BASE_URL .. "/ack",
			HttpService:JSONEncode({ state = stateStr }),
			Enum.HttpContentType.ApplicationJson
		)
	end)
end

local pausedByBridge = false

local function applyPauseState(shouldPause: boolean)
	if shouldPause and not pausedByBridge then
		pausedByBridge = true
		postAck("paused")
		local ok, err = pcall(function()
			RunService:Pause()
		end)
		if not ok then
			pausedByBridge = false
			warn("[FeedbackBridge] RunService:Pause() failed:", err)
			return
		end
		-- While paused, wait on network I/O long-poll so we resume the moment the user hits Save/Cancel
		task.spawn(function()
			while pausedByBridge do
				local okGet, body = pcall(function()
					return HttpService:GetAsync(BASE_URL .. "/wait-resume", true)
				end)
				if not okGet then
					-- Recorder closed or unreachable -> safety resume so Studio never stays stuck
					pausedByBridge = false
					pcall(function()
						RunService:Run()
					end)
					postAck("running")
					return
				end
				local okDec, decoded = pcall(function()
					return HttpService:JSONDecode(body)
				end)
				if okDec and typeof(decoded) == "table" and decoded.paused == false then
					pausedByBridge = false
					pcall(function()
						RunService:Run()
					end)
					postAck("running")
					return
				end
			end
		end)
	elseif (not shouldPause) and pausedByBridge then
		pausedByBridge = false
		pcall(function()
			RunService:Run()
		end)
		postAck("running")
	end
end

-- Fast command poll loop (~200ms) while running so pausing feels instant
task.spawn(function()
	local backoff = 0.25
	while true do
		if plugin:GetSetting("FeedbackBridgeEnabled") == false then
			task.wait(2.0)
			continue
		end
		if not pausedByBridge then
			local ok, body = pcall(function()
				return HttpService:GetAsync(BASE_URL .. "/command", true)
			end)
			if ok then
				backoff = 0.25
				local okDec, data = pcall(function()
					return HttpService:JSONDecode(body)
				end)
				if okDec and typeof(data) == "table" and data.paused == true then
					applyPauseState(true)
				end
			else
				backoff = math.min(4.0, backoff + 0.5)
			end
		end
		task.wait(backoff)
	end
end)

-- Telemetry snapshot loop (every 1.0s while running)
task.spawn(function()
	local backoff = 1.0
	while true do
		if plugin:GetSetting("FeedbackBridgeEnabled") == false then
			task.wait(2.0)
			continue
		end
		if not pausedByBridge then
			local ok, respBody = pcall(function()
				local body = HttpService:JSONEncode(buildSnapshot())
				return HttpService:PostAsync(BASE_URL .. "/telemetry", body, Enum.HttpContentType.ApplicationJson)
			end)
			if ok then
				backoff = 1.0
				local okDec, data = pcall(function()
					return HttpService:JSONDecode(respBody)
				end)
				if okDec and typeof(data) == "table" and data.paused == true then
					applyPauseState(true)
				end
			else
				backoff = math.min(5.0, backoff + 1.0)
			end
		end
		task.wait(backoff)
	end
end)
