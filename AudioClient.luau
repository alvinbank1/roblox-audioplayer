
local AudioPlayer = {}

local ReplicatedStorage = game:GetService("ReplicatedStorage")
local SoundService = game:GetService("SoundService")
local RunService = game:GetService("RunService")









--------------------------------------

local MAX_VOICES = 1000 -- ** 너무 크게 설정하면 로블 제한 도달해서 다른 소리 안들립니다 적당히 설정하세요

local BASE_FREQUENCY = 440 -- 440hz
local MAX_PLAYBACK_SPEED = 20 -- 건들지 마세요

local OUTPUT_RATE = 44100 -- 건들지 마세요
local START_BUFFER_FRAMES = 10 -- 건들지 마세요

--------------------------------------

















local Volume = 1.5

local SoundParent = SoundService

-- ==========================================
-- RemoteEvent
-- ==========================================

local AudioBinary = ReplicatedStorage:WaitForChild("AudioBinary")

-- ==========================================
-- 사운드 템플릿
-- ==========================================

local template = script:WaitForChild("Sine440hz")

-- ==========================================
-- 상태
-- ==========================================

local receiving = false
local finished = false

local expectedBytes = 0
local expectedChunks = 0
local receivedChunks = 0
local receivedBytes = 0

local pendingData = ""

local headerRead = false

local frameCount = 0
local parsedFrames = 0

local sampleRate = 0
local fftSize = 0
local hopLength = 0

local frequencyMultiplier = 0
local FRAME_DURATION = 0

local frameQueue = {}
local queueIndex = 1

local voices = {}

local playing = false
local connection = nil

local playbackFrameIndex = 0

local started = false
local eventConnection = nil

-- ==========================================
-- 설정 API
-- ==========================================

function AudioPlayer.SetVolume(value)

	Volume = math.max(0, value)

end

function AudioPlayer.SetSoundParent(parent)

	assert(
		typeof(parent) == "Instance",
		"SoundParent는 Instance여야 합니다."
	)

	SoundParent = parent

end

function AudioPlayer.SetPosition(position)

	assert(
		typeof(position) == "Vector3",
		"Position은 Vector3여야 합니다."
	)

	local part = Instance.new("Part")

	part.Name = "AudioPlayerPosition"
	part.Size = Vector3.new(0.1, 0.1, 0.1)
	part.Transparency = 1
	part.Anchored = true
	part.CanCollide = false
	part.CanTouch = false
	part.CanQuery = false
	part.Position = position
	part.Parent = workspace

	SoundParent = part

	return part

end

-- ==========================================
-- 바이너리 파서
-- ==========================================

local function readU16(data, offset)

	local a, b = string.byte(data, offset, offset + 1)

	if not b then
		error("U16 데이터 손상")
	end

	return a + b * 256

end

local function readU32(data, offset)

	local a, b, c, d = string.byte(data, offset, offset + 3)

	if not d then
		error("U32 데이터 손상")
	end

	return a + b * 256 + c * 65536 + d * 16777216

end

-- ==========================================
-- 바이너리 헤더
-- ==========================================

local function readHeader(data)

	if #data < 24 then
		error("바이너리 헤더가 너무 짧습니다.")
	end

	local magic = string.sub(data, 1, 4)

	local version = string.byte(data, 5)
	local flags = string.byte(data, 6)

	if magic ~= "AFB1" then
		error("잘못된 바이너리 매직")
	end

	if version ~= 1 then
		error("지원하지 않는 바이너리 버전")
	end

	if bit32.band(flags, 1) == 0 then
		error("분석이 완료되지 않은 데이터")
	end

	frameCount = readU32(data, 13)
	sampleRate = readU32(data, 17)
	fftSize = readU16(data, 21)
	hopLength = readU16(data, 23)

	if sampleRate <= 0 or fftSize <= 0 or hopLength <= 0 then
		error("잘못된 오디오 헤더 설정")
	end

	frequencyMultiplier = sampleRate / fftSize
	FRAME_DURATION = hopLength / OUTPUT_RATE


end

-- ==========================================
-- 사운드 생성
-- ==========================================

local function getVoice(index)

	if voices[index] then
		return voices[index]
	end

	if index > MAX_VOICES then
		return nil
	end

	local sound = template:Clone()

	sound.Name = "SineVoice_" .. index
	sound.Looped = true
	sound.Volume = 0
	sound.Parent = SoundParent

	sound:Play()

	voices[index] = sound

	return sound

end

-- ==========================================
-- 프레임 적용
-- ==========================================

local function applyFrame(frame)

	local components = frame.components or {}

	local count = math.min(#components, MAX_VOICES)

	for i = 1, count do

		if not voices[i] then
			getVoice(i)
		end

	end

	for i = 1, count do

		local component = components[i]
		local sound = voices[i]

		local frequency = component.frequency or 0
		local amplitude = component.amplitude or 0

		if frequency > 0 and amplitude > 0 then

			local speed = frequency / BASE_FREQUENCY

			if speed > MAX_PLAYBACK_SPEED then
				sound.Volume = 0
			else
				sound.PlaybackSpeed = math.clamp(speed, 0.1, MAX_PLAYBACK_SPEED)

				sound.Volume = math.clamp(
					amplitude * Volume,
					0,
					1
				)
			end

		else

			sound.Volume = 0

		end

	end

	for i = count + 1, #voices do
		voices[i].Volume = 0
	end

end

-- ==========================================
-- 사운드 정리
-- ==========================================

local function destroyAllVoices()

	for i = 1, #voices do

		local sound = voices[i]

		if sound then
			sound:Stop()
			sound:Destroy()
		end

	end

	table.clear(voices)

end

-- ==========================================
-- 재생 종료
-- ==========================================

local function stopPlayback()

	if connection then
		connection:Disconnect()
		connection = nil
	end

	destroyAllVoices()

	table.clear(frameQueue)

	queueIndex = 1

	playing = false
	finished = false
	receiving = false

	playbackFrameIndex = 0


end

-- ==========================================
-- 재생 시작
-- ==========================================

local function startPlayback()

	if playing then
		return
	end

	if queueIndex > #frameQueue then
		return
	end

	playing = true

	local nextFrameTime = os.clock()


	connection = RunService.Heartbeat:Connect(function()

		local now = os.clock()

		if now < nextFrameTime then
			return
		end

		if queueIndex <= #frameQueue then

			local frame = frameQueue[queueIndex]

			queueIndex += 1

			applyFrame(frame)

			playbackFrameIndex += 1

			nextFrameTime += FRAME_DURATION

			if nextFrameTime < now then
				nextFrameTime = now + FRAME_DURATION
			end

		elseif finished then

			if parsedFrames >= frameCount then
				stopPlayback()
				return
			end

		end

		if queueIndex > 200 then

			local remaining = {}

			for i = queueIndex, #frameQueue do
				remaining[#remaining + 1] = frameQueue[i]
			end

			frameQueue = remaining
			queueIndex = 1

		end

	end)

end

-- ==========================================
-- 프레임 파싱
-- ==========================================

local function parseFrames()

	if not headerRead then

		if #pendingData < 24 then
			return
		end

		readHeader(pendingData)

		pendingData = string.sub(pendingData, 25)

		headerRead = true

	end

	local offset = 1

	while true do

		local remaining = #pendingData - offset + 1

		if remaining < 6 then
			break
		end

		local index = readU32(pendingData, offset)
		local componentCount = readU16(pendingData, offset + 4)

		local frameSize = 6 + componentCount * 6

		if remaining < frameSize then
			break
		end

		offset += 6

		local componentsToRead = math.min(componentCount, MAX_VOICES)

		local components = table.create(componentsToRead)

		for i = 1, componentsToRead do

			local frequencyBin = readU16(pendingData, offset)
			local amplitudeValue = readU16(pendingData, offset + 2)

			offset += 6

			components[i] = {
				frequency = frequencyBin * frequencyMultiplier,
				amplitude = amplitudeValue / 65535
			}

		end

		local skippedComponents = componentCount - componentsToRead

		offset += skippedComponents * 6

		frameQueue[#frameQueue + 1] = {
			index = index,
			components = components
		}

		parsedFrames += 1

	end

	if offset > 1 then
		pendingData = string.sub(pendingData, offset)
	end

	if not playing then

		local queuedFrames = #frameQueue - queueIndex + 1

		if queuedFrames >= START_BUFFER_FRAMES then
			startPlayback()
		elseif finished and queuedFrames > 0 then
			startPlayback()
		end

	end

end

-- ==========================================
-- 초기화
-- ==========================================

local function initialize(totalBytes, chunkCount)

	if connection then
		connection:Disconnect()
		connection = nil
	end

	destroyAllVoices()

	table.clear(frameQueue)

	queueIndex = 1

	playing = false
	finished = false
	receiving = true

	expectedBytes = totalBytes
	expectedChunks = chunkCount

	receivedChunks = 0
	receivedBytes = 0

	pendingData = ""

	headerRead = false

	frameCount = 0
	parsedFrames = 0

	sampleRate = 0
	fftSize = 0
	hopLength = 0

	frequencyMultiplier = 0
	FRAME_DURATION = 0

	playbackFrameIndex = 0


end

-- ==========================================
-- 수신 처리
-- ==========================================

local function onAudioEvent(action, arg1, arg2, arg3)

	local success, result = pcall(function()

		if action == "START" then

			initialize(arg1, arg3)

		elseif action == "CHUNK" then

			if not receiving then
				return
			end

			local chunkIndex = arg1
			local chunk = arg2

			if typeof(chunk) ~= "string" then
				error("잘못된 바이너리 청크")
			end

			if chunkIndex ~= receivedChunks + 1 then
				error("청크 순서 오류: " .. tostring(chunkIndex))
			end

			receivedChunks += 1
			receivedBytes += #chunk

			pendingData ..= chunk

			parseFrames()

		elseif action == "END" then

			if not receiving then
				return
			end

			if arg1 ~= expectedChunks then
				error("전송 청크 개수 불일치")
			end

			if receivedChunks ~= expectedChunks then
				error("수신 청크 개수 불일치")
			end

			if receivedBytes ~= expectedBytes then
				error("수신 바이너리 크기 불일치")
			end

			parseFrames()

			if not headerRead then
				error("헤더를 수신하지 못했습니다.")
			end

			if #pendingData ~= 0 then
				error("마지막 프레임 데이터가 손상되었습니다.")
			end

			if parsedFrames ~= frameCount then
				error("프레임 개수 불일치: " .. parsedFrames .. " / " .. frameCount)
			end

			finished = true
			receiving = false


			if not playing and queueIndex <= #frameQueue then
				startPlayback()
			end

		end

	end)

	if not success then

		warn("[AUDIO ERROR]", result)

		receiving = false
		finished = true

		if not playing then
			destroyAllVoices()
		end

	end

end

-- ==========================================
-- 시작 API
-- ==========================================

function AudioPlayer.Start()

	if started then
		return
	end

	started = true

	eventConnection = AudioBinary.OnClientEvent:Connect(onAudioEvent)


end

-- ==========================================
-- 정지 API
-- ==========================================

function AudioPlayer.Stop()

	stopPlayback()

end

-- ==========================================
-- 모듈 반환
-- ==========================================

return AudioPlayer
