if vim.g.loaded_herdr_nvim_session then
  return
end
vim.g.loaded_herdr_nvim_session = true

vim.api.nvim_create_autocmd("StdinReadPre", {
  group = vim.api.nvim_create_augroup("herdr_nvim_session_stdin", { clear = true }),
  callback = function()
    vim.g.started_with_stdin = true
  end,
})

vim.api.nvim_create_autocmd("VimEnter", {
  group = vim.api.nvim_create_augroup("herdr_nvim_session_auto", { clear = true }),
  once = true,
  nested = true,
  callback = function()
    if vim.g.herdr_nvim_session_disable_auto_setup then
      return
    end
    local mod = require("herdr-nvim-session")
    if not mod.is_configured() then
      mod._auto_setup()
    end
  end,
})

vim.api.nvim_create_user_command("HerdrSessionStatus", function()
  local info = require("herdr-nvim-session").status()
  local lines = {
    "herdr-nvim-session:",
    "  active: " .. tostring(info.active),
    "  in_herdr: " .. tostring(info.in_herdr),
    "  pane_id: " .. tostring(info.pane_id or "-"),
    "  backend: " .. (info.using_persistence_nvim and "persistence.nvim" or "standalone"),
    "  herdr_session: " .. tostring(info.session_file or "-"),
    "  cwd_session: " .. tostring(info.cwd_session_file or "-"),
  }
  vim.notify(table.concat(lines, "\n"), vim.log.levels.INFO, { title = "herdr-nvim-session" })
end, { desc = "Show Herdr Neovim session persistence status" })

vim.api.nvim_create_user_command("HerdrSessionSave", function()
  local ok = require("herdr-nvim-session").save()
  if ok then
    vim.notify("Session saved", vim.log.levels.INFO, { title = "herdr-nvim-session" })
  else
    vim.notify("Session not saved (inactive or non-persistent buffer)", vim.log.levels.WARN, { title = "herdr-nvim-session" })
  end
end, { desc = "Save current Neovim and Herdr pane session" })

vim.api.nvim_create_user_command("HerdrSessionStop", function()
  require("herdr-nvim-session").stop()
  vim.notify("Session persistence stopped for this Neovim instance", vim.log.levels.INFO, { title = "herdr-nvim-session" })
end, { desc = "Stop saving and clear Herdr pane state for this Neovim instance" })
