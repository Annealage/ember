/**
 * The omp extension Ember loads (``-e``) when a run opts into deferred tools.
 *
 * omp mounts the host's tools as commands of its ``bash`` tool: ``<tool> --help``
 * returns a schema and ``<tool> --arg value`` runs the tool. On its own ``bash``
 * also runs any program and reaches the filesystem and the network. This guard
 * blocks every call except the one use the transport exists for: one command
 * line that runs one of this session's own devices (the mounted host tools).
 *
 * A ``bash`` call passes only if all of these hold:
 *
 * - its only argument is ``command``;
 * - ``command`` is a device name followed by words, and nothing else. A word is
 *   made of bare characters that no shell treats as syntax, single-quoted text,
 *   and double-quoted text without ``$``, a backtick, ``\`` or ``!``. A control
 *   operator, redirect, substitution, glob, brace, variable or comment cannot
 *   appear outside a single-quoted string, where the shell reads it as text;
 * - no word, once its quotes are removed, starts with ``@`` or has ``@`` right after
 *   a ``=``: omp reads the file such an argument names and uses its text as the
 *   argument (``<tool> @FILE``, ``--flag @FILE``, ``--json=@FILE``), a read of any file.
 *
 * ``<device>`` must be one of the names in ``ANNEALAGE_XD_DEVICES`` (a JSON
 * array the host sets), so the built-in commands (``resolve``, ``propose``,
 * ``eval`` and the rest) and any tool the host did not register are refused too.
 * The device's own call, which omp raises as a nested ``tool_call`` under the
 * device's name, is passed on the same list. Every other tool name is refused.
 *
 * It fails closed. A missing or malformed device list leaves an empty set that
 * refuses everything, and a handler that throws or times out is turned into a
 * block by omp. It does NOT fail closed on a load failure: omp skips an ``-e``
 * extension that is missing, does not parse or throws while loading, and starts
 * unguarded without a word. The last thing the factory does is register the
 * ``annealage-xd-guard`` command, so the host asks ``get_available_commands``
 * after start and refuses to run a prompt unless ``GUARD_COMMAND`` is listed with
 * ``source: "extension"`` (a ``.omp/commands/<name>.md`` file in the working directory
 * is listed under the same name, as ``file``).
 */

const GUARD_COMMAND = "annealage-xd-guard";

const NAME = "[A-Za-z0-9_.-]+";
/** Characters a shell reads as plain text in any position of an argument. */
const BARE = "[A-Za-z0-9_.,:=@%+/-]";
const SINGLE_QUOTED = "'[^']*'";
const DOUBLE_QUOTED = '"[^"\\\\$`!]*"';
const WORD = `(?:${BARE}|${SINGLE_QUOTED}|${DOUBLE_QUOTED})+`;
const COMMAND = new RegExp(`^ *(${NAME})((?: +${WORD})*) *$`);
const WORDS = new RegExp(WORD, "g");
/** What omp's tool command parser reads as a file: ``@FILE``, alone or after ``=``. */
const FILE_ARGUMENT = /(?:^|=)@/;

/** The text of a word with its quotes removed, which is what omp receives. */
function unquote(word) {
	return word.replace(/'([^']*)'|"([^"]*)"/g, (_, single, double) => single ?? double);
}

/** The device names the host set, or null when they are missing or malformed. */
function loadDevices() {
	try {
		const names = JSON.parse(process.env.ANNEALAGE_XD_DEVICES ?? "null");
		if (Array.isArray(names) && names.every((name) => typeof name === "string" && name.length > 0)) {
			return new Set(names);
		}
	} catch {
		// Falls through to null: no device list means no device.
	}
	return null;
}

function block(reason) {
	return { block: true, reason: `Blocked: ${reason}` };
}

export default function (pi) {
	const devices = loadDevices();
	pi.on("tool_call", async (event) => {
		if (devices === null) return block("the device list for this session is missing or malformed");
		if (event.toolName === "bash") {
			const input = event.input;
			const command = input !== null && typeof input === "object" ? input.command : undefined;
			if (typeof command !== "string" || Object.keys(input).length !== 1) {
				return block("bash takes one command and nothing else");
			}
			const match = COMMAND.exec(command);
			if (match === null) {
				return block(
					"bash runs one tool command only: no pipe, redirect, substitution or variable. " +
						"Put JSON or text with special characters in single quotes",
				);
			}
			if (!devices.has(match[1])) return block(`${match[1]} is not a tool in this session`);
			for (const word of match[2].match(WORDS) ?? []) {
				if (FILE_ARGUMENT.test(unquote(word))) return block("an argument cannot read a file: no @ at the start");
			}
			return undefined;
		}
		if (devices.has(event.toolName)) return undefined;
		return block(`${event.toolName} is not available in this session`);
	});
	pi.registerCommand(GUARD_COMMAND, {
		description: "Present when the xd guard is loaded",
		handler: async () => {},
	});
}
