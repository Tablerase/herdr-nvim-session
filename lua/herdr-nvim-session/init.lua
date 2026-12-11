local M = {}

local uv = vim.uv or vim.loop

local DEFAULTS = {
  auto_restore = true,
  auto_restore_on_dir = true,
  skip_cwd_restore_if_active = true,
  restore_neotree = true,
  debounce_ms = 500,
  cursor_hold_debounce_ms = 2000,
  cleanup_neotree = true,
  use_persistence_nvim = true,
  ignored_filetypes = { "gitcommit", "gitrebase", "jj", "crontab", "sudoers", "pass" },
  ignored_basenames = { "COMMIT_EDITMSG", "MERGE_MSG", "git-rebase-todo" },
  ignored_path_prefixes = { "/dev/shm/" },
  respect_privacy_flags = true,
  strip_sensitive_sessionoptions = true,
  state_dir = nil,
}

local MAX_JSON_BYTES = 65536

local config = vim.deepcopy(DEFAULTS)
local configured = false
local active = false
local interactive_session = false
local restoring = false
local startup_handled = false
local opened_with_dir_arg = false
local save_timer = nil
local save_due_at = nil

local function to_set(list)
  local set = {}
  for _, item in ipairs(list or {}) do
    set[item] = true
  end
  return set
end

local function has_control_bytes(s)
  return type(s) ~= "string" or s:find("[\r\n%z]") ~= nil
end

local function is_valid_abs_dir_path(p)
  if type(p) ~= "string" or p == "" or has_control_bytes(p) then
    return false
  end
  return p:sub(1, 1) == "/"
end

local function base_state_dir()
  if is_valid_abs_dir_path(config.state_dir) then
    return config.state_dir
  end
  local env_dir = vim.env.HERDR_NVIM_STATE_DIR
  if is_valid_abs_dir_path(env_dir) then
    return env_dir
  end
  return vim.fn.stdpath("state") .. "/herdr-nvim-session"
end

local function is_safe_dir(dir)
  if has_control_bytes(dir) then
    return false
  end
  local st = uv.fs_lstat(dir)
  if not st or st.type ~= "directory" then
    return false
  end
  if uv.getuid and st.uid ~= uv.getuid() then
    return false
  end
  if bit and bit.band(st.mode, tonumber("022", 8)) ~= 0 then
    return false
  end
  return true
end

local function is_safe_session_file(file)
  if has_control_bytes(file) then
    return false
  end
  local parent = vim.fn.fnamemodify(file, ":h")
  if not is_safe_dir(parent) then
    return false
  end
  local st = uv.fs_lstat(file)
  if not st or st.type ~= "file" then
    return false
  end
  if uv.getuid and st.uid ~= uv.getuid() then
    return false
  end
  if bit and bit.band(st.mode, tonumber("022", 8)) ~= 0 then
    return false
  end
  return true
end

local function mkdir_secure(dir)
  if has_control_bytes(dir) then
    return false
  end
  vim.fn.mkdir(dir, "p", tonumber("700", 8))
  return is_safe_dir(dir)
end

local function random_hex(nbytes)
  if uv.random then
    local ok, raw = pcall(uv.random, nbytes)
    if ok and type(raw) == "string" and #raw == nbytes then
      local hex = {}
      for i = 1, #raw do
        hex[i] = string.format("%02x", string.byte(raw, i))
      end
      return table.concat(hex)
    end
  end
  return string.format("%d_%d", vim.fn.getpid(), uv.hrtime())
end

local function herdr_context()
  if vim.env.HERDR_ENV ~= "1" then
    return nil
  end
  -- Skip nested Neovim (e.g. inside :terminal) so it cannot clobber or delete outer pane state
  if vim.env.NVIM and vim.env.NVIM ~= "" then
    return nil
  end
  local pane_id = vim.env.HERDR_PANE_ID
  local socket_path = vim.env.HERDR_SOCKET_PATH
  if not pane_id or pane_id == "" or not socket_path or socket_path == "" or has_control_bytes(socket_path) then
    return nil
  end
  local sock_st = uv.fs_lstat(socket_path)
  if not sock_st or sock_st.type ~= "socket" then
    return nil
  end
  if uv.getuid and sock_st.uid ~= uv.getuid() then
    return nil
  end
  local socket_hash = vim.fn.sha256(socket_path)
  local pane_key = vim.fn.sha256(pane_id)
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
  if has_control_bytes(target) then
    return nil
  end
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

local function has_ignored_prefix(path, prefixes)
  if type(path) ~= "string" or path == "" then
    return false
  end
  for _, prefix in ipairs(prefixes or {}) do
    if type(prefix) == "string" and prefix ~= "" and path:sub(1, #prefix) == prefix then
      return true
    end
  end
  return false
end

local function is_transient_edit()
  local no_swap = (not vim.o.swapfile) or (vim.o.updatecount == 0)
  local no_shada = (vim.o.shada == "") or (vim.o.shadafile == "NONE")
  if config.respect_privacy_flags and no_swap and no_shada then
    return true
  end

  local ignored_ft = to_set(config.ignored_filetypes)
  local ignored_names = to_set(config.ignored_basenames)

  for _, buf in ipairs(vim.api.nvim_list_bufs()) do
    if vim.api.nvim_buf_is_valid(buf) then
      if ignored_ft[vim.bo[buf].filetype] then
        return true
      end
      local name = vim.api.nvim_buf_get_name(buf)
      if name ~= "" then
        local base = vim.fn.fnamemodify(name, ":t")
        if ignored_names[base] or has_ignored_prefix(name, config.ignored_path_prefixes) then
          return true
        end
      end
    end
  end

  local argc = vim.fn.argc()
  for i = 0, argc - 1 do
    local arg = vim.fn.argv(i)
    if type(arg) == "string" and arg ~= "" then
      local base = vim.fn.fnamemodify(arg, ":t")
      local full = vim.fn.fnamemodify(arg, ":p")
      if ignored_names[base] or has_ignored_prefix(arg, config.ignored_path_prefixes) or has_ignored_prefix(full, config.ignored_path_prefixes) then
        return true
      end
    end
  end
  return false
end

local function real_file_buffers()
  local ignored_ft = to_set(config.ignored_filetypes)
  local ignored_names = to_set(config.ignored_basenames)
  local bufs = {}
  for _, b in ipairs(vim.api.nvim_list_bufs()) do
    if vim.api.nvim_buf_is_valid(b) and vim.bo[b].buflisted and vim.bo[b].buftype == "" then
      local ft = vim.bo[b].filetype
      local name = vim.api.nvim_buf_get_name(b)
      local base = name ~= "" and vim.fn.fnamemodify(name, ":t") or ""
      if
        not ignored_ft[ft]
        and not ignored_names[base]
        and not has_ignored_prefix(name, config.ignored_path_prefixes)
        and name ~= ""
        and vim.fn.isdirectory(name) == 0
        and not name:match("neo%-tree ")
      then
        bufs[#bufs + 1] = b
      end
    end
  end
  return bufs
end

local function cleanup_stray_dir_buffers()
  for _, b in ipairs(vim.api.nvim_list_bufs()) do
    if vim.api.nvim_buf_is_valid(b) and vim.bo[b].buflisted and vim.bo[b].buftype == "" and not vim.bo[b].modified then
      local name = vim.api.nvim_buf_get_name(b)
      if name ~= "" and vim.fn.isdirectory(name) == 1 and #vim.fn.win_findbuf(b) == 0 then
        pcall(vim.api.nvim_buf_delete, b, { force = true })
      end
    end
  end
end

local function canonical_dir(dir)
  if not is_valid_abs_dir_path(dir) then
    return nil
  end
  local real = uv.fs_realpath(dir)
  if type(real) == "string" and is_valid_abs_dir_path(real) then
    return real
  end
  local trimmed = dir:gsub("/+$", "")
  return trimmed ~= "" and trimmed or "/"
end

local function read_safe_json(path)
  if not is_safe_session_file(path) then
    return nil
  end
  local flags = bit and bit.bor(uv.constants.O_RDONLY, uv.constants.O_NOFOLLOW or 0) or "r"
  local fd = uv.fs_open(path, flags, 0)
  if not fd then
    return nil
  end
  local fst = uv.fs_fstat(fd)
  if
    not fst
    or fst.type ~= "file"
    or (uv.getuid and fst.uid ~= uv.getuid())
    or (bit and bit.band(fst.mode, tonumber("022", 8)) ~= 0)
    or fst.size <= 0
    or fst.size > MAX_JSON_BYTES
  then
    pcall(uv.fs_close, fd)
    return nil
  end
  local content = uv.fs_read(fd, fst.size, 0)
  pcall(uv.fs_close, fd)
  if type(content) ~= "string" then
    return nil
  end
  local ok, data = pcall(vim.json.decode, content)
  if not ok or type(data) ~= "table" then
    return nil
  end
  return data
end

local function is_pid_alive(pid)
  if type(pid) ~= "number" or pid <= 0 or math.floor(pid) ~= pid then
    return false, false
  end
  local ok, res, err, err_name = pcall(uv.kill, pid, 0)
  if not ok then
    return false, false
  end
  if res == 0 then
    return true, false
  end
  local is_dead = (err_name == "ESRCH") or (err == "ESRCH")
  return false, is_dead
end

local function active_marker_path()
  return base_state_dir() .. "/active/" .. tostring(vim.fn.getpid()) .. ".json"
end

local function remove_active_marker()
  local path = active_marker_path()
  local st = uv.fs_lstat(path)
  if st and st.type == "file" then
    pcall(uv.fs_unlink, path)
  end
end

local function get_neotree_state()
  if not package.loaded["neo-tree"] then
    return false, nil
  end
  local ok_mgr, manager = pcall(require, "neo-tree.sources.manager")
  if not ok_mgr or type(manager) ~= "table" or type(manager.get_state_for_window) ~= "function" then
    return false, nil
  end
  local tabs = { vim.api.nvim_get_current_tabpage() }
  for _, tab in ipairs(vim.api.nvim_list_tabpages()) do
    if tab ~= tabs[1] then
      tabs[#tabs + 1] = tab
    end
  end
  for _, tab in ipairs(tabs) do
    if vim.api.nvim_tabpage_is_valid(tab) then
      for _, win in ipairs(vim.api.nvim_tabpage_list_wins(tab)) do
        if vim.api.nvim_win_is_valid(win) then
          local buf = vim.api.nvim_win_get_buf(win)
          if vim.api.nvim_buf_is_valid(buf) and vim.bo[buf].filetype == "neo-tree" then
            local ok_st, st = pcall(manager.get_state_for_window, win)
            if
              ok_st
              and type(st) == "table"
              and (st.name == nil or st.name == "filesystem")
              and type(st.path) == "string"
              and is_valid_abs_dir_path(st.path)
              and vim.fn.isdirectory(st.path) == 1
            then
              return true, canonical_dir(st.path) or st.path
            end
            return true, nil
          end
        end
      end
    end
  end
  return false, nil
end

local function is_other_live_nvim_in_cwd(target_cwd)
  local real_target = canonical_dir(target_cwd)
  if not real_target then
    return false
  end
  local my_pid = vim.fn.getpid()

  local active_dir = base_state_dir() .. "/active"
  if is_safe_dir(active_dir) then
    local req = uv.fs_scandir(active_dir)
    if req then
      while true do
        local name, ftype = uv.fs_scandir_next(req)
        if not name then
          break
        end
        local pid_str = name:match("^(%d+)%.json$")
        if pid_str and (ftype == nil or ftype == "file") then
          local file_pid = tonumber(pid_str)
          if file_pid and file_pid ~= my_pid then
            local full = active_dir .. "/" .. name
            local data = read_safe_json(full)
            if data and data.pid == file_pid and type(data.cwd) == "string" then
              local alive, is_dead = is_pid_alive(file_pid)
              if alive then
                local other_cwd = canonical_dir(data.cwd)
                if other_cwd and other_cwd == real_target then
                  return true
                end
              elseif is_dead then
                pcall(uv.fs_unlink, full)
              end
            end
          end
        end
      end
    end
  end

  local ctx = herdr_context()
  if ctx and is_safe_dir(ctx.dir) then
    local req = uv.fs_scandir(ctx.dir)
    if req then
      while true do
        local name, ftype = uv.fs_scandir_next(req)
        if not name then
          break
        end
        if name:match("^[0-9a-f]+%.json$") and (ftype == nil or ftype == "file") then
          local full = ctx.dir .. "/" .. name
          if full ~= ctx.meta_file then
            local data = read_safe_json(full)
            if data and type(data.pid) == "number" and data.pid ~= my_pid and type(data.cwd) == "string" then
              local alive = is_pid_alive(data.pid)
              if alive then
                local other_cwd = canonical_dir(data.cwd)
                if other_cwd and other_cwd == real_target then
                  return true
                end
              end
            end
          end
        end
      end
    end
  end

  return false
end

local function atomic_write(path, content)
  if has_control_bytes(path) then
    return false
  end
  local dir = vim.fn.fnamemodify(path, ":h")
  if not mkdir_secure(dir) then
    return false
  end
  local tmp = path .. ".tmp." .. random_hex(12)
  local flags = bit
      and bit.bor(uv.constants.O_CREAT, uv.constants.O_EXCL, uv.constants.O_WRONLY, uv.constants.O_NOFOLLOW or 0)
    or "wx"
  local fd, open_err = uv.fs_open(tmp, flags, tonumber("600", 8))
  if not fd then
    local _ = open_err
    return false
  end
  local ok_write = uv.fs_write(fd, content, -1)
  local ok_sync = ok_write and uv.fs_fsync(fd)
  local ok_close = uv.fs_close(fd)
  if not ok_write or not ok_sync or not ok_close then
    pcall(uv.fs_unlink, tmp)
    return false
  end
  local ok_rename = uv.fs_rename(tmp, path)
  if not ok_rename then
    pcall(uv.fs_unlink, tmp)
    return false
  end
  return true
end

local function with_safe_sessionoptions(fn)
  if not config.strip_sensitive_sessionoptions then
    return fn()
  end
  local saved = vim.o.sessionoptions
  local filtered = {}
  for part in saved:gmatch("[^,]+") do
    if part ~= "terminal" and part ~= "globals" then
      filtered[#filtered + 1] = part
    end
  end
  vim.o.sessionoptions = table.concat(filtered, ",")
  local ok, res = pcall(fn)
  vim.o.sessionoptions = saved
  if not ok then
    return false
  end
  return res
end

local function save_mksession_atomic(path)
  if has_control_bytes(path) then
    return false
  end
  local dir = vim.fn.fnamemodify(path, ":h")
  if not mkdir_secure(dir) then
    return false
  end
  local tmp = path .. ".tmp." .. random_hex(12)
  local ok = with_safe_sessionoptions(function()
    local ran = pcall(vim.api.nvim_cmd, {
      cmd = "mksession",
      bang = true,
      args = { tmp },
      mods = { silent = true, emsg_silent = true },
      magic = { file = false, bar = false },
    }, {})
    return ran
  end)
  if ok and uv.fs_lstat(tmp) then
    pcall(uv.fs_chmod, tmp, tonumber("600", 8))
    if is_safe_session_file(tmp) and uv.fs_rename(tmp, path) then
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
  if not file or has_control_bytes(file) or not is_safe_session_file(file) then
    return false
  end
  if persistence and type(persistence.fire) == "function" then
    pcall(persistence.fire, "LoadPre")
  else
    pcall(vim.api.nvim_exec_autocmds, "User", { pattern = "HerdrSessionLoadPre" })
  end
  local ok = pcall(vim.api.nvim_cmd, {
    cmd = "source",
    args = { file },
    mods = { silent = true, emsg_silent = true },
    magic = { file = false, bar = false },
  }, {})
  cleanup_ghost_neotree_buffers()
  if persistence and type(persistence.fire) == "function" then
    pcall(persistence.fire, "LoadPost")
  else
    pcall(vim.api.nvim_exec_autocmds, "User", { pattern = "HerdrSessionLoadPost" })
  end
  return ok
end

local function existing_cwd_session(persistence)
  if persistence then
    local file = persistence.current()
    if file and is_safe_session_file(file) then
      return file
    end
    file = persistence.current({ branch = false })
    if file and is_safe_session_file(file) then
      return file
    end
    return nil
  end
  local standalone = standalone_cwd_session_file()
  if standalone and is_safe_session_file(standalone) then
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
  if save_timer and not save_timer:is_closing() then
    pcall(save_timer.stop, save_timer)
    pcall(save_timer.close, save_timer)
  end
  save_timer = nil
  save_due_at = nil
end

local function write_active_marker(cwd)
  if not active or not (interactive_session or is_interactive()) or is_transient_edit() then
    return false
  end
  local target = canonical_dir(cwd or vim.fn.getcwd())
  if not target then
    return false
  end
  local payload = {
    pid = vim.fn.getpid(),
    cwd = target,
    updated_at = os.time(),
  }
  return atomic_write(active_marker_path(), vim.json.encode(payload) .. "\n")
end

---@param opts? table
---@return boolean
function M.save(opts)
  if not active or restoring or not (interactive_session or is_interactive()) or is_transient_edit() then
    return false
  end

  write_active_marker()

  local persistence = get_persistence()
  if persistence and type(persistence.active) == "function" and not persistence.active() then
    return false
  end

  local nt_open, nt_dir
  if type(opts) == "table" and opts.neotree_open ~= nil then
    nt_open = opts.neotree_open == true
    nt_dir = opts.neotree_dir
  else
    nt_open, nt_dir = get_neotree_state()
  end

  local has_files = #real_file_buffers() > 0
  if has_files then
    cleanup_stray_dir_buffers()
    if persistence then
      with_safe_sessionoptions(function()
        pcall(persistence.save)
      end)
    else
      local cwd_file = standalone_cwd_session_file()
      if cwd_file then
        save_mksession_atomic(cwd_file)
      end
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
    pid = vim.fn.getpid(),
    cwd = vim.fn.getcwd(),
    session_file = session_file,
    open_dir = opened_with_dir_arg and not has_files,
    neotree_open = nt_open,
    neotree_dir = (type(nt_dir) == "string" and is_valid_abs_dir_path(nt_dir)) and nt_dir or vim.NIL,
    updated_at = os.time(),
  }
  return atomic_write(ctx.meta_file, vim.json.encode(meta) .. "\n")
end

local function schedule_save(delay_ms)
  if not active or restoring then
    return
  end
  local delay = delay_ms or config.debounce_ms
  local new_due = uv.now() + delay
  if save_timer and not save_timer:is_closing() and save_due_at and save_due_at <= new_due then
    return
  end
  if not save_timer then
    save_timer = uv.new_timer()
  end
  if not save_timer or save_timer:is_closing() then
    return
  end
  save_due_at = new_due
  save_timer:stop()
  save_timer:start(
    delay,
    0,
    vim.schedule_wrap(function()
      save_due_at = nil
      M.save()
    end)
  )
end

local function handle_startup()
  if startup_handled then
    return
  end
  startup_handled = true

  -- Always clear restore marker before any early returns so child processes never inherit it
  local is_herdr_restore = vim.env.HERDR_NVIM_RESTORE == "1"
  if vim.env.HERDR_NVIM_RESTORE ~= nil then
    vim.env.HERDR_NVIM_RESTORE = nil
  end

  if not active or not is_interactive() or is_transient_edit() then
    return
  end
  interactive_session = true

  local persistence = get_persistence()
  local ctx = herdr_context()

  local argc = vim.fn.argc()
  local single_dir = argc == 1 and vim.fn.isdirectory(vim.fn.argv(0)) == 1
  if single_dir then
    opened_with_dir_arg = true
  end

  local saved_neotree_open = false
  local saved_neotree_dir = nil
  if is_herdr_restore and ctx then
    local meta = read_safe_json(ctx.meta_file)
    if meta and meta.neotree_open == true then
      saved_neotree_open = true
      if
        type(meta.neotree_dir) == "string"
        and is_valid_abs_dir_path(meta.neotree_dir)
        and vim.fn.isdirectory(meta.neotree_dir) == 1
      then
        saved_neotree_dir = meta.neotree_dir
      end
    end
  end

  restoring = true
  local restored = false
  local ok_restore = pcall(function()
    if is_herdr_restore and ctx then
      if is_safe_session_file(ctx.session_file) then
        if config.cleanup_neotree then
          pcall(vim.cmd, "Neotree close")
        end
        restored = source_session_file(persistence, ctx.session_file)
      end
    elseif config.auto_restore and (argc == 0 or (config.auto_restore_on_dir and single_dir)) then
      local effective_cwd = single_dir and vim.fn.fnamemodify(vim.fn.argv(0), ":p") or vim.fn.getcwd()
      local skip_due_to_live = config.skip_cwd_restore_if_active and is_other_live_nvim_in_cwd(effective_cwd)
      if not skip_due_to_live then
        local cd_ok = true
        if single_dir then
          cd_ok = pcall(vim.api.nvim_set_current_dir, effective_cwd)
        end
        if cd_ok then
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
      end
    end
  end)
  restoring = false

  write_active_marker()

  local should_reopen_neotree = is_herdr_restore
    and config.restore_neotree
    and saved_neotree_open
    and saved_neotree_dir ~= nil

  if should_reopen_neotree then
    vim.schedule(function()
      if ok_restore and restored and config.cleanup_neotree then
        cleanup_ghost_neotree_buffers()
      end
      local ok_cmd, nt_cmd = pcall(require, "neo-tree.command")
      if ok_cmd and type(nt_cmd) == "table" and type(nt_cmd.execute) == "function" then
        local action = (#real_file_buffers() > 0) and "show" or "focus"
        pcall(nt_cmd.execute, { action = action, dir = saved_neotree_dir })
      end
      schedule_save(500)
    end)
  else
    if ok_restore and restored and config.cleanup_neotree then
      vim.schedule(function()
        if package.loaded["neo-tree"] then
          pcall(vim.cmd, "Neotree close")
        end
        cleanup_ghost_neotree_buffers()
      end)
    end
    schedule_save(300)
  end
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
    { "BufReadPost", "BufWritePost", "BufDelete", "WinEnter", "WinClosed", "TabEnter", "FocusLost" },
    {
      group = group,
      callback = function()
        schedule_save(config.debounce_ms)
      end,
    }
  )

  vim.api.nvim_create_autocmd("DirChanged", {
    group = group,
    callback = function()
      write_active_marker()
      schedule_save(config.debounce_ms)
    end,
  })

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
      local nt_open, nt_dir = get_neotree_state()
      if config.cleanup_neotree and package.loaded["neo-tree"] then
        pcall(vim.cmd, "Neotree close")
      end
      M.save({ neotree_open = nt_open, neotree_dir = nt_dir })
    end,
  })

  vim.api.nvim_create_autocmd("VimLeave", {
    group = group,
    callback = function()
      remove_active_marker()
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
  local persistence = get_persistence()
  if persistence and type(persistence.stop) == "function" then
    pcall(persistence.stop)
  end
  remove_active_marker()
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
  local nt_open, nt_dir = get_neotree_state()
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
    has_herdr_session = ctx ~= nil and is_safe_session_file(ctx.session_file),
    has_cwd_session = cwd_file ~= nil,
    other_live_nvim_in_cwd = is_other_live_nvim_in_cwd(vim.fn.getcwd()),
    neotree_open = nt_open,
    neotree_dir = nt_dir,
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
