
local AudioSender = {}

local HttpService = game:GetService("HttpService")
local ReplicatedStorage = game:GetService("ReplicatedStorage")

-- ==========================================
-- 설정
-- ==========================================

local SERVER = "http://audioserver.altercar.kro.kr:9999" -- 파이썬 서버 주소

local AudioBinary = ReplicatedStorage:WaitForChild("AudioBinary")

local CHUNK_SIZE = 24000
local CHUNKS_PER_BATCH = 4
local BATCH_WAIT = 0

-- ==========================================
-- 바이너리 전송
-- ==========================================

local function sendBinary(data)

	local totalBytes = #data
	local chunkCount = math.ceil(totalBytes / CHUNK_SIZE)


	AudioBinary:FireAllClients(
		"START",
		totalBytes,
		CHUNK_SIZE,
		chunkCount
	)

	task.wait(0.1)

	local sendStart = os.clock()

	for chunkIndex = 1, chunkCount do

		local startOffset = (chunkIndex - 1) * CHUNK_SIZE + 1
		local endOffset = math.min(
			startOffset + CHUNK_SIZE - 1,
			totalBytes
		)

		local chunk = string.sub(
			data,
			startOffset,
			endOffset
		)

		AudioBinary:FireAllClients(
			"CHUNK",
			chunkIndex,
			chunk
		)


		if chunkIndex % CHUNKS_PER_BATCH == 0 then
			task.wait(BATCH_WAIT)
		end

	end

	AudioBinary:FireAllClients(
		"END",
		chunkCount
	)


end

-- ==========================================
-- 오디오 처리
-- ==========================================

function AudioSender.Start(AUDIO_URL)

	local success, result = pcall(function()


		local requestStart = os.clock()

		local binaryData = HttpService:GetAsync(
			SERVER
				.. "/process_sound?url="
				.. HttpService:UrlEncode(AUDIO_URL)
		)

		sendBinary(binaryData)


	end)

	if not success then
		warn("[SERVER ERROR]", result)
		return false
	end

	return true

end

return AudioSender
