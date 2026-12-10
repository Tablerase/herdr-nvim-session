local M = {}

local uv = vim.uv or vim.loop

local DEFAULTS = {
  auto_restore = true,
  auto_restore_on_dir = true,
  debounce_ms = 500,
  cursor_hold_debounce_ms = 2000,
  cleanup_neotree = true,
  use_persistence_nvim = true,
  ignored_filetypes = { "gitcommit", "gitrebase", "jj" },
  ignored_basenames = { "COMMIT_EDITMSG", "MERGE_MSG", "git-rebase-todo" },
  state_dir = nil,
}

local config = vim.deepcopy(DEFAULTS)
local configured = false
local active = false
local interactive_session = false
local restoring = false
local startup_handled = false
local opened_with_dir_arg = false
local save_timer = nil

local function to_set(list)
  local set = {}
  for _, item in ipairs(list or {}) do
    set[item] = true
  end
  return set
end

local function base_state_dir()
  if type(config.state_dir) == "string" and config.state_dir ~= "" then
    return config.state_dir
  end
  local env_dir = vim.env.HERDR_NVIM_STATE_DIR
  if env_dir and env_dir ~= "" then
    return env_dir
  end
  return vim.fn.stdpath("state") .. "/herdr-nvim"
end

local function herdr_context()
  if vim.env.HERDR_ENV ~= "1" then
    return nil
  end
  local pane_id = vim.env.HERDR_PANE_ID
  local socket_path = vim.env.HERDR_SOCKET_PATH
  if not pane_id or pane_id == "" or not socket_path or socket_path == "" then
    return nil
  end
  local socket_hash = vim.fn.sha256(socket_path)
  local pane_key = pane_id:gsub("[^%w%-_]", "_")
  local dir = base_state_dir() .. "/" .. socket_hash
  return {
    pane_id = pane_id,
    socket_path = socket_path,
    dir = dir,
    meta_file = dir .. "/" .. pane_key .. ".json",
    session_file = dir .. "/" .. pane_key .. ".vim",
  }
end

local function get_persistence()
  if not config.use_persistence_nvim then
    return nil
  end
  local ok, persistence = pcall(require, "persistence")
  if ok and type(persistence) == "table" and type(persistence.save) == "function" then
    return persistence
  end
  return nil
end

local function standalone_cwd_session_file(cwd)
  local target = cwd or vim.fn.getcwd()
  return base_state_dir() .. "/cwd/" .. vim.fn.sha256(target) .. ".vim"
end

local function is_stdin()
  if vim.g.started_with_stdin then
    return true
  end
  local uis = vim.api.nvim_list_uis()
  return uis[1] ~= nil and uis[1].stdout_tty and not uis[1].stdin_tty
end

local function is_interactive()
  return #vim.api.nvim_list_uis() > 0 and not is_stdin()
end

local function is_transient_edit()
  local ignored_ft = to_set(config.ignored_filetypes)
  local ignored_names = to_set(config.ignored_basenames)

  for _, buf in ipairs(vim.api.nvim_list_bufs()) do
    if vim.api.nvim_buf_is_valid(buf) and ignored_ft[vim.bo[buf].filetype] then
      return true
    end
  end
  if vim.fn.argc() > 0 then
    local arg0 = vim.fn.argv(0)
    if type(arg0) == "string" then
      local base = vim.fn.fnamemodify(arg0, ":t")
      if ignored_names[base] then
        return true
      end
    end
  end
  return false
end

local function real_file_buffers()
  local ignored_ft = to_set(config.ignored_filetypes)
  local bufs = {}
  for _, b in ipairs(vim.api.nvim_list_bufs()) do
    if vim.api.nvim_buf_is_valid(b) and vim.bo[b].buflisted and vim.bo[b].buftype == "" then
      local ft = vim.bo[b].filetype
      local name = vim.api.nvim_buf_get_name(b)
      if not ignored_ft[ft] and name ~= "" and vim.fn.isdirectory(name) == 0 and not name:match("neo%-tree ") then
        bufs[#bufs + 1] = b
      end
    end
  end
  return bufs
end

local function atomic_write(path, content)
  local dir = vim.fn.fnamemodify(path, ":h")
  vim.fn.mkdir(dir, "p")
  local tmp = path .. ".tmp." .. vim.fn.getpid()
  local f = io.open(tmp, "wb")
  if not f then
    return false
  end
  f:write(content)
  f:close()
  local ok = uv.fs_rename(tmp, path)
  if not ok then
    pcall(uv.fs_unlink, tmp)
    return false
  end
  return true
end

local function save_mksession_atomic(path)
  local dir = vim.fn.fnamemodify(path, ":h")
  vim.fn.mkdir(dir, "p")
  local tmp = path .. ".tmp." .. vim.fn.getpid()
  local ok = pcall(vim.cmd, "silent! mksession! " .. vim.fn.fnameescape(tmp))
  if ok and vim.fn.filereadable(tmp) == 1 then
    if uv.fs_rename(tmp, path) then
      return true
    end
  end
  pcall(uv.fs_unlink, tmp)
  return false
end

local function cleanup_ghost_neotree_buffers()
  if not config.cleanup_neotree then
    return
  end
  local ghost_bufs = {}
  for _, b in ipairs(vim.api.nvim_list_bufs()) do
    if vim.api.nvim_buf_is_valid(b) then
      local name = vim.api.nvim_buf_get_name(b)
      if name:match("neo%-tree ") and vim.bo[b].filetype ~= "neo-tree" then
        ghost_bufs[#ghost_bufs + 1] = b
      end
    end
  end
  for _, b in ipairs(ghost_bufs) do
    for _, win in ipairs(vim.fn.win_findbuf(b)) do
      local tab = vim.api.nvim_win_get_tabpage(win)
      if #vim.api.nvim_tabpage_list_wins(tab) > 1 then
        pcall(vim.api.nvim_win_close, win, true)
      end
    end
    pcall(vim.api.nvim_buf_delete, b, { force = true })
  end

  local cur = vim.api.nvim_get_current_buf()
  if
    vim.api.nvim_buf_is_valid(cur)
    and vim.api.nvim_buf_get_name(cur) == ""
    and vim.bo[cur].buftype == ""
    and not vim.bo[cur].modified
    and vim.api.nvim_buf_line_count(cur) <= 1
    and (vim.api.nvim_buf_get_lines(cur, 0, 1, false)[1] or "") == ""
  then
    local real = real_file_buffers()
    if #real > 0 then
      pcall(vim.api.nvim_set_current_buf, real[1])
      pcall(vim.api.nvim_buf_delete, cur, { force = true })
    end
  end
end

local function source_session_file(persistence, file)
  if not file or vim.fn.filereadable(file) == 0 then
    return false
  end
  if persistence and type(persistence.fire) == "function" then
    persistence.fire("LoadPre")
  else
    vim.api.nvim_exec_autocmds("User", { pattern = "HerdrSessionLoadPre" })
  end
  vim.cmd("silent! source " .. vim.fn.fnameescape(file))
  cleanup_ghost_neotree_buffers()
  if persistence and type(persistence.fire) == "function" then
    persistence.fire("LoadPost")
  else
    vim.api.nvim_exec_autocmds("User", { pattern = "HerdrSessionLoadPost" })
  end
  return true
end

local function existing_cwd_session(persistence)
  if persistence then
    local file = persistence.current()
    if file and vim.fn.filereadable(file) == 1 then
      return file
    end
    file = persistence.current({ branch = false })
    if file and vim.fn.filereadable(file) == 1 then
      return file
    end
    return nil
  end
  local standalone = standalone_cwd_session_file()
  if vim.fn.filereadable(standalone) == 1 then
    return standalone
  end
  return nil
end

local function clear_herdr_state()
  local ctx = herdr_context()
  if not ctx then
    return
  end
  pcall(uv.fs_unlink, ctx.meta_file)
  pcall(uv.fs_unlink, ctx.session_file)
end

local function stop_timer()
  if save_timer then
    save_timer:stop()
    save_timer:close()
    save_timer = nil
  end
end

---@return boolean
function M.save()
  if not active or restoring or not (interactive_session or is_interactive()) or is_transient_edit() then
    return false
  end

  local persistence = get_persistence()
  if persistence and type(persistence.active) == "function" and not persistence.active() then
    return false
  end

  local has_files = #real_file_buffers() > 0
  if has_files then
    if persistence then
      pcall(persistence.save)
    else
      save_mksession_atomic(standalone_cwd_session_file())
    end
  end

  local ctx = herdr_context()
  if not ctx then
    return has_files
  end

  local session_file = vim.NIL
  if has_files then
    if save_mksession_atomic(ctx.session_file) then
      session_file = ctx.session_file
    end
  else
    pcall(uv.fs_unlink, ctx.session_file)
  end

  local meta = {
    pane_id = ctx.pane_id,
    socket_path = ctx.socket_path,
    cwd = vim.fn.getcwd(),
    session_file = session_file,
    open_dir = opened_with_dir_arg and not has_files,
    updated_at = os.time(),
  }
  return atomic_write(ctx.meta_file, vim.json.encode(meta) .. "\n")
end

local function schedule_save(delay_ms)
  if not active or restoring then
    return
  end
  if not save_timer then
    save_timer = uv.new_timer()
  end
  if not save_timer then
    return
  end
  save_timer:stop()
  save_timer:start(delay_ms or config.debounce_ms, 0, vim.schedule_wrap(M.save))
end

local function handle_startup()
  if startup_handled then
    return
  end
  startup_handled = true

  if not active or not is_interactive() or is_transient_edit() then
    return
  end
  interactive_session = true

  local persistence = get_persistence()
  local ctx = herdr_context()
  local is_herdr_restore = vim.env.HERDR_NVIM_RESTORE == "1"
  if is_herdr_restore then
    vim.env.HERDR_NVIM_RESTORE = nil
  end

  local argc = vim.fn.argc()
  local single_dir = argc == 1 and vim.fn.isdirectory(vim.fn.argv(0)) == 1
  if single_dir then
    opened_with_dir_arg = true
  end

  restoring = true
  local restored = false
  if is_herdr_restore and ctx then
    if vim.fn.filereadable(ctx.session_file) == 1 then
      if config.cleanup_neotree then
        pcall(vim.cmd, "Neotree close")
      end
      restored = source_session_file(persistence, ctx.session_file)
    end
  elseif config.auto_restore and (argc == 0 or (config.auto_restore_on_dir and single_dir)) then
    if single_dir then
      local target = vim.fn.fnamemodify(vim.fn.argv(0), ":p")
      pcall(vim.cmd.cd, vim.fn.fnameescape(target))
    end
    local cwd_session = existing_cwd_session(persistence)
    if cwd_session then
      local dir_buf = single_dir and vim.api.nvim_get_current_buf() or nil
      if config.cleanup_neotree then
        pcall(vim.cmd, "Neotree close")
      end
      restored = source_session_file(persistence, cwd_session)
      if
        restored
        and dir_buf
        and vim.api.nvim_buf_is_valid(dir_buf)
        and vim.fn.isdirectory(vim.api.nvim_buf_get_name(dir_buf)) == 1
      then
        pcall(vim.api.nvim_buf_delete, dir_buf, { force = true })
      end
    end
  end

  if restored and config.cleanup_neotree then
    vim.schedule(function()
      if package.loaded["neo-tree"] then
        pcall(vim.cmd, "Neotree close")
      end
      cleanup_ghost_neotree_buffers()
    end)
  end
  restoring = false

  schedule_save(300)
end

function M.start()
  active = true
  local group = vim.api.nvim_create_augroup("herdr_nvim_session", { clear = true })

  vim.api.nvim_create_autocmd("VimEnter", {
    group = group,
    nested = true,
    callback = handle_startup,
  })

  vim.api.nvim_create_autocmd(
    { "BufReadPost", "BufWritePost", "BufDelete", "WinEnter", "TabEnter", "DirChanged", "FocusLost" },
    {
      group = group,
      callback = function()
        schedule_save(config.debounce_ms)
      end,
    }
  )

  vim.api.nvim_create_autocmd("CursorHold", {
    group = group,
    callback = function()
      schedule_save(config.cursor_hold_debounce_ms)
    end,
  })

  vim.api.nvim_create_autocmd("VimLeavePre", {
    group = group,
    callback = function()
      stop_timer()
      if config.cleanup_neotree and package.loaded["neo-tree"] then
        pcall(vim.cmd, "Neotree close")
      end
      M.save()
    end,
  })

  vim.api.nvim_create_autocmd("VimLeave", {
    group = group,
    callback = function()
      local persistence = get_persistence()
      local p_stopped = persistence and type(persistence.active) == "function" and not persistence.active()
      -- Clean user quit (:q, :qa, :wq, ZZ) has exiting == 0 and dying == 0.
      -- SIGHUP (Herdr stop / PTY close) and SIGTERM (PC shutdown) have exiting == 1.
      if not active or p_stopped or (vim.v.exiting == 0 and vim.v.dying == 0) then
        clear_herdr_state()
      end
    end,
  })
end

function M.stop()
  active = false
  stop_timer()
  pcall(vim.api.nvim_del_augroup_by_name, "herdr_nvim_session")
  clear_herdr_state()
end

---@return boolean
function M.active()
  return active
end

---@return table
function M.status()
  local ctx = herdr_context()
  local persistence = get_persistence()
  local cwd_file = existing_cwd_session(persistence)
  return {
    active = active,
    in_herdr = ctx ~= nil,
    pane_id = ctx and ctx.pane_id or nil,
    socket_path = ctx and ctx.socket_path or nil,
    state_dir = base_state_dir(),
    meta_file = ctx and ctx.meta_file or nil,
    session_file = ctx and ctx.session_file or nil,
    cwd_session_file = cwd_file,
    using_persistence_nvim = persistence ~= nil,
    has_herdr_session = ctx ~= nil and vim.fn.filereadable(ctx.session_file) == 1,
    has_cwd_session = cwd_file ~= nil,
  }
end

---@param opts? table
function M.setup(opts)
  configured = true
  config = vim.tbl_deep_extend("force", vim.deepcopy(DEFAULTS), opts or {})
  M.start()
  if vim.v.vim_did_enter == 1 then
    handle_startup()
  end
end

---@return boolean
function M.is_configured()
  return configured
end

function M._auto_setup()
  if configured then
    return
  end
  M.setup()
  handle_startup()
end

return M
