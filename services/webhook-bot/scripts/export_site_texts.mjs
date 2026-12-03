// Exports the bot.xosting.net texts (error explanations, field labels, update types) to
// JSON for the Telegram bot, so both use one source: deploy/bot-site/public/assets/i18n.js.
//   node services/webhook-bot/scripts/export_site_texts.mjs > services/webhook-bot/app/site_texts.json
import { ERRORS, ERROR_RULES, FIELDS, UPDATE_TYPES, NOT_DEFAULT } from "../../../deploy/bot-site/public/assets/i18n.js";
const out = {
  source: "deploy/bot-site/public/assets/i18n.js",
  rules: ERROR_RULES.map((r) => ({ re: r.re.source, flags: r.re.flags, key: r.key, only: r.only || null })),
  errors: ERRORS,
  fields: FIELDS,
  update_types: UPDATE_TYPES,
  not_default: [...NOT_DEFAULT],
};
process.stdout.write(JSON.stringify(out, null, 1) + "\n");
