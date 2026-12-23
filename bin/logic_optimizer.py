"""
Logic Optimizer for Clausewitz/Paradox Scripting (Stellaris, etc.)

This script parses, optimizes, and formats Paradox script files.
It performs logical simplifications (De Morgan's laws, double negation removal,
merging nested blocks), standardizes syntax (lowercasing specific keys), and
formats the output with consistent indentation.

It works as a standalone tool or as a module.
"""
import re
import copy
import sys
import io
from collections import defaultdict
import json
import argparse

__version__ = "0.7.1"

USE_COUNT_TRIGGERS = False # Dev option to switch from any_ to count_ triggers (except NON_COUNT_TRIGGERS)
USE_ANY_TRIGGERS = False # Dev option to switch from count_ to any_ triggers (except NON_ANY_TRIGGERS)
# Dev option (CLI --with-vfix only, never passed by the extension): tag every repair of broken or
# leftover syntax with an inline '# Vfix' comment, appended to the node's own comment when it has
# one - so a hand-checked file shows where the tool had to fix something:
# 'NOR = { exists = X  X = { C } }' -> 'NOT = { # Vfix ...'.
WITH_VFIX = False
CAN_MERGE_SCOPES = False # Dev option to allow merging of scopes like owner, system, etc. (with some safeguards) TODO: restrict more
# Dev option: inside a 'custom_tooltip' a two-child 'OR'/'NAND' is written back as the trigger 'if'
# it means ('_revert_disjunction_to_if'). Off by default: a tooltip only keeps its conditionals
# ('IF_IMPLICATION_EXCEPTION_KEYS'), and the disjunction stays as written.
CONVERT_TOOLTIP_DISJUNCTION_TO_IF = False
NO_COMPACT = False
USE_SAFE_NAVIGATION = False # v4.4: legacy flag, True = fold, False = revert
# Explicit safe navigation mode chosen by the driver:
#   'auto'   - mirror the file's own style (fold files that already use safe navigation)
#   'fold'   - always create 'scope? = { ... }'
#   'revert' - always expand 'scope? = { ... }' back to exists/if form
#   'ignore' - never touch safe navigation in either direction
# None keeps the legacy behaviour driven by USE_SAFE_NAVIGATION.
SAFE_NAVIGATION_MODE = None
_ACTIVE_SAFE_NAV = 'fold' # resolved per document in process_text()
# Conditional rewrites, BETA. On by default here, because the script is also imported as a
# standalone utility by other tools (mod-updater4.4.py); the VS Code extension turns them off
# by default through its 'paradox-formatter.conditionalConversions' setting (or
# --no-conditional-conversions on the command line):
#   * a trigger 'if = { limit = L body }' becomes the implication 'OR = { NOT = { L } body }'
#     (an empty-bodied 'if' plus a following 'else' becomes one OR),
#   * complementary OR branches 'OR = { AND = { A B } AND = { NOT = { A } C } }' fold back
#     into 'if = { limit = { A } B } else = { C }', and
#   * a conditional whose limit negates one conjunct of the previous 'if' moves in front of it
#     and turns that 'if' into an 'else_if' without the negated conjunct - 'A B' followed by
#     'not A' becomes 'if not A ... else_if B ...', which drops a trigger leaf.
# With them off, conditionals are left in the form they were written in.
CONDITIONAL_CONVERSIONS = True

# The 'exactly one of {A, B, ...}' fold has its own switch, because it is the one rewrite that
# *creates* a counted trigger rather than re-spelling conditionals that are already there. Also on
# by default here; the VS Code extension keeps it off behind its
# 'paradox-formatter.calcTrueIfConversions' setting (or --no-calc-true-if-conversions on the
# command line), so the two groups can be enabled independently.
CALC_TRUE_IF_CONVERSIONS = True

# How that pattern - 'OR = { AND = { not A B } AND = { A not B } }' - is written:
#   'calc_true_if' - 'calc_true_if = { amount = 1 A B }': one node instead of three (default).
#                    Stellaris 2.1+ only, because '=' on 'amount' read as 'at least' before that
#                    (the built-in tooltip said so, and vanilla had no other spelling) - so files
#                    targeted at an older version want 'or_nand' or 'auto',
#   'or_nand'      - 'AND = { OR = { A B } NAND = { A B } }': works in every version, but only
#                    exists for two members - 'at most one of three' has no OR/NAND spelling,
#   'auto'         - mirror the file's own style: the compact form when the document already
#                    relies on the modern 'amount >= ...' spelling, the OR/NAND pair otherwise.
XOR_FORM = 'calc_true_if'
_ACTIVE_XOR_FORM = 'calc_true_if' # resolved per document in process_text()

def configure_for_stellaris_version(version_nr):
	"""
	Set feature flags based on the Stellaris version being targeted.
	Call this from your driver script before invoking process_text().

	Accepts a string ('4.5', 'v4.4', '3.12') or a numeric float/int (4.5, 4).
	Float inputs use the integer part as major and the decimal as minor
	(e.g. 4.5 → major=4, minor=5).

	Example:
	    import logic_optimizer
	    logic_optimizer.configure_for_stellaris_version('4.5')   # enables safe nav
	    logic_optimizer.configure_for_stellaris_version(4.5)     # same, float
	    logic_optimizer.configure_for_stellaris_version('3.12')  # disables safe nav
	    An explicit SAFE_NAVIGATION_MODE (or --safe-navigation) takes precedence over this flag.
	"""
	global USE_SAFE_NAVIGATION
	try:
		if isinstance(version_nr, (int, float)):
			# Numeric input: extract major/minor directly
			major = int(version_nr)
			# Fractional part: e.g. 4.5 → 5, 4.0 → 0
			minor = int(round((version_nr - major) * 100))
			# Strip trailing zeros: 4.50 → minor=5, not 50
			while minor and minor % 10 == 0:
				minor //= 10
		else:
			clean = str(version_nr).strip().lstrip('vV')
			parts = clean.split('.')
			major = int(parts[0])
			minor = int(parts[1]) if len(parts) > 1 else 0
		# Safe navigation (?=) syntax was introduced in Stellaris 4.4
		USE_SAFE_NAVIGATION = (major, minor) >= (4, 4)
	except (ValueError, IndexError, TypeError):
		pass  # unparseable version — keep current defaults

NON_ANY_TRIGGERS = { # STEADY UPDATE: unfortunataly unharmonized triggers
	"count_deposits",
	"count_end_cycle_systems",
	"count_exact_species",
	"count_owned_pop_amount",
	"count_owned_workforce",
	"count_potential_war_participants",
	"count_ship_size_in_system",
	"count_species",
	"count_species_traits",
	"count_starbase_buildings",
	"count_starbase_modules",
	"count_starbase_sizes",
	"count_systems_with_aura",
	"count_tech_options",
	"count_unlocked_active_accords",
	"count_used_naval_cap",
	"count_war_participants",
}
NON_COUNT_TRIGGERS = { # STEADY UPDATE: unfortunataly unharmonized triggers or scripted triggers
	"any_valid_lured_critter_fleet",
	"any_available_random_trait_by_tag"
	"any_available_random_trait_by_tag_evopred"
}

is_decimal_re = re.compile(r"^-?\d+(\.\d+)?$")
negated_ops = {'>': '<=', '<': '>=', '>=': '<', '<=': '>', '!=': '=', '=': '!='}

triggerScopes = r"leader|owner|controller|overlord|space_owner|(?:prev){1,4}|(?:from){1,4}|root|this|event_target:[\w@]+|owner_or_space_owner"
SCOPES = triggerScopes + r"|design|megastructure|planet|ship|pop_group|fleet|cosmic_storm|capital_scope|sector_capital|capital_star|system_star|solar_system|star|orbit|army|ambient_object|species|owner_species|owner_main_species|founder_species|bypass|pop_faction|war|federation|starbase|deposit|sector|archaeological_site|first_contact|spy_network|espionage_operation|espionage_asset|agreement|situation|astral_rift"
# 'switch' gets handled hybrid; can't contain trigger nodes like 'calc_true_if'
RAW_BLOCKS = ('in_breach_of', 'discrete_terms', 'resource_terms ', '')
HYBRID_RAW_BLOCKS = ('switch', 'inverted_switch') # , 'random_list' TODO
RAW_BLOCKS = RAW_BLOCKS + HYBRID_RAW_BLOCKS

KEYWORDS_TO_LOWER_START = (
	'ROOT.', 'PREV.', 'FROM.', 'OWNER.', 'CONTROLLER.'
)
KEYWORDS_TO_LOWER_END = (
	'.ROOT', '.PREV', '.FROM', '.OWNER', '.CONTROLLER'
)
KEYWORDS_TO_LOWER = VAL_KEYWORDS_TO_LOWER = KEYWORDS_TO_LOWER_LIST = (
	# Scopes
	'ROOT', 'PREV', 'FROMFROM', 'FROMFROMFROM', 'FROMFROMFROMFROM', 'THIS', 'Owner', 'Controller', "From", "FromFrom", "Root", "Prev"
)
KEYWORDS_TO_LOWER += (   # Flow Control & Commands
	'BREAK', 'CONTINUE' #  'MODIFIER', 'DEFAULT', 'FACTOR'
)
VAL_KEYWORDS_TO_LOWER += ('Yes', 'No', 'YES', 'NO', 'FROM', "From")
KEYWORDS_TO_LOWER_LIST += ('FROM', 'OWNER', 'EFFECT', 'TRIGGER', 'SWITCH','IF', 'ELSE', 'ELSE_IF', 'LIMIT', 'WHILE' )

# Containers that negate every child they hold. A negation written directly inside one of them is
# a double negation and cancels there: the 'NOT' inside a 'NOR' in the NOR branch of the walk, the
# one inside a 'NAND' in '_fold_nand_of_negations'. That is why the count_ -> any_ rewrite may write
# 'NOT = { any_X = { } }' in either of them without checking what holds it.
# Scopes that are NOT implicit AND blocks.
NEGATION_LOGIC_KEYS = {'NOT', 'NOR', 'NAND'}
EXPLICIT_LOGIC_KEYS = KEYWORDS_TO_UPPER = NEGATION_LOGIC_KEYS.union({'OR'})
EXPLICIT_LOGIC_KEYS.add('calc_true_if')
KEYWORDS_TO_UPPER.add('AND')
# Lists that OR their children (a 'NOT' holds one child and is read the same way): a solo trigger
# 'if' whose limit is false gives the list its own default - false - so it reads 'limit AND body'
# there ('_if_conjunction_node'). An ANDed list reads the same conditional as 'limit implies body'.
OR_CONTEXT_KEYS = ('OR', 'NOR', 'NOT')
# Scopes that cannot have negations pushed into them
NON_NEGATABLE_SCOPES = ( 'if', 'else_if', 'else', 'while', 'switch', 'inverted_switch', 'calc_true_if' ) # , 'trigger', 'limit'
# Scopes where only trigger conditions are evaluated (IF effects are NOT valid here)
TRIGGER_CONTEXT_SCOPES = {
	'limit', 'potential', 'allow', 'trigger',
	'NOR', 'NAND', 'NOT', 'OR', 'AND',
	'modifier', 'ai_weight', 'weight_modifier', 'calc_true_if',
	"possible", "visible", "valid", # "abort_trigger", 'destroy_trigger', 'hidden_trigger',
	# A tooltip wrapper holds trigger script: in the 4.4 script tree 1835 of them hold trigger
	# content and none holds an effect verb - 'tooltip' is the one that wraps effects (356
	# blocks, no trigger-only ones), and that is the one in EFFECT_CONTEXT_SCOPES.
	'custom_tooltip', 'parameters'
}
# 'has_owner = yes' does not name a scope, so it can only be folded into a directly
# following owner-like scope block. Every entry must be a scope link that exists
# whenever 'has_owner = yes' holds on the same scope (see safe navigation section).
HAS_OWNER_SCOPE_GUARDS = ('owner', 'space_owner')
# Scope links that can never be missing, so 'not (scope exists and X)' may safely be
# pushed into them as 'scope = { not X }'. Everything else needs the existence check
# to stay, either as 'scope? = { ... }' or by keeping the block inside the NOT.
ALWAYS_PRESENT_SCOPES = ('root', 'this')
# Containers whose children are ORed (or ANDed and then negated): a guard inside them does not
# cover its siblings, so an 'exists' guard pair must never be *inherited* from there into another
# child ('guaranteed_scopes'). 'NAND' belongs here as well - its children are ANDed *and the whole
# thing negated*, so an 'exists' guard there proves nothing about its siblings.
GUARD_INHERIT_BLOCKED = ('OR', 'NOR', 'NOT', 'NAND', 'calc_true_if')
# Containers that AND their children and then negate the whole thing. Folding a guard into a '?'
# block is still sound there, because the '?' block keeps the existence *inside* the same
# conjunction: 'NAND = { exists = X  X = { C } }' and 'NAND = { X? = { C } }' both read
# 'not(E and C)'. What must never happen is collapsing the container itself onto the block - that
# is what turned 'not(E and C)' into 'E and C' (the NAND expansion further down is what handles
# that shape now).
GUARD_FOLD_NEGATED_AND = ('NOT', 'NAND')


def _guard_fold_allowed(parent_key):
	"""May a guard and its scope block be folded into one '?' node in a list under 'parent_key'?

	Only where the context really is 'guard AND scope': a conjunctive list, or a container that
	ANDs its children - and negates the whole, which a single '?' child survives, since the
	existence stays inside the negated conjunction. Inside OR/NOR the siblings are ORed and
	'calc_true_if' counts them, so the fold would change the meaning there.
	"""
	parent_key = str(parent_key or '')
	return parent_key not in GUARD_INHERIT_BLOCKED or parent_key in GUARD_FOLD_NEGATED_AND


# Shapes the optimizer recognises and deliberately leaves alone: collected per document
# (deduplicated) and reported once by 'process_text', which the CLI mirrors into its JSON. Nothing
# here costs anything unless a shape actually matches - the format loop is the hot path.
LAST_HINTS = []
# Prefix for a hint ('' = none). The extension passes the file's relative path via --source-name.
SOURCE_NAME = ''

# Positive evidence that script can only be trigger script, used to recognise a trigger
# conditional inside a container we know nothing about (scripted triggers and similar).
# Comparisons exist only in triggers, and these names/prefixes are trigger-only; anything
# unknown is deliberately not accepted.
TRIGGER_COMPARISON_OPS = ('>', '>=', '<', '<=', '!=')
TRIGGER_ONLY_KEYWORDS = ('exists', 'fail_text') # 'count', 'value',
TRIGGER_KEY_PREFIXES = ("is_", "has_", "any_", "can_","num_", 'all_', "check_", "allows_", "allowed_", "was_", "exists", "years_passed", "count_", "uses_")

# Effect verbs and effect containers: a conditional body holding one of these can never be
# trigger script, so the trigger guess stops there and leaves the conditional as written.
EFFECT_KEY_PREFIXES = (
	'set_', 'add_', 'remove_', 'change_', 'kill_', 'give_', 'clear_', 'enable_', 'disable_',
	'activate_', 'deactivate_', 'destroy_', 'create_', 'launch_', 'spawn_', 'play_', 'queue_',
	'unlock_', 'lock_', 'steal_', 'reverse_', 'research_', 'establish_', 'cancel_', 'begin_',
	'end_', 'close_', 'open_', 'declare_', 'start_', 'stop_', 'apply_', 'pop_',
	'switch_', 'multiply_', 'divide_', 'save_', 'export_'
)
EFFECT_KEY_KEYWORDS = ('log', 'order_by', 'position', 'weights')
# A conditional holding one of these is never rewritten as an OR: tooltips work in both
# trigger and effect script, and moving them into a branch (or into the negated limit)
# would change when they are shown.
IF_IMPLICATION_EXCEPTION_KEYS = ('custom_tooltip', 'text') # 'fail_text'
# Containers that hold effects only: inside them 'if = { limit = L body }' can be folded
# into 'scope? = { body }' ("if the scope exists, run body"). In trigger containers the
# same conditional means 'L implies body' and has to become an OR instead.
EFFECT_CONTEXT_SCOPES = frozenset((
	'immediate', 'option', 'after', 'effect', 'tooltip', 'on_success', 'on_fail', 'hidden_effect',
	'success', 'fail', 'abort', 'while', 'random_list', 'random', 'then',
))

# Containers that start a fresh effect execution: a 'break' can never reach past one of these, so
# they reset the reach check in the recursion below. Deliberately its own set rather than
# EFFECT_CONTEXT_SCOPES: the containers a 'break' passes straight through are simply absent from
# it - 'hidden_effect' and the weighted blocks ('random_list', 'random', 'then') - and so are the
# loops and scripts that capture it instead ('while'/'inline_script', see BREAK_CAPTURE_KEYS). A
# missing key here only makes the check stricter, which is the safe direction.
EFFECT_ROOTS = frozenset((
	'immediate', 'option', 'after', 'effect',
	'success', 'fail', 'abort',
	'on_success', 'on_fail',
	'on_start', 'on_complete', 'on_cancel', 'on_monthly',
))
BREAK_CAPTURE_KEYS = ('while', 'inline_script')

TRIGGER_QUANTIFIER = ('any_', 'count_')
EFFECT_QUANTIFIER = ('every_', 'ordered_', 'random_')
# Blocks that share the 'random_' prefix but are *not* scope iterators: a weighted list, an AI
# weight table, a name list and a weighted event table. None of them takes a 'limit', so
# dissolving an 'if' into one of them would produce invalid script.
EFFECT_ITERATOR_NON_SCOPES = ('random_list', 'random_weight', 'random_names', 'random_events')
# NO_TRIGGER_VAL = {'add', 'factor', 'mult', 'multiply', 'base', 'weight'}

SCOPES_RE = re.compile(f"^(?:{SCOPES})$")

def _negate_numerical_comparison_recursively(node, dry_run=False, guaranteed_scopes=None):
	"""
	Takes a node and recursively traverses it.
	If it finds a leaf that is a numerical comparison that can be negated,
	it negates it (if dry_run is False) and returns True.
	Returns True on success.
	"""
	key = node.get('key', '')
	op = node.get('op')
	val = node.get('val')
	# Min,Max value pairs
	SPECIAL_NEGATION_VALUES = {'has_starbase_size': ['starbase_outpost', 'starbase_citadel']}

	# Case 1: The node itself is a direct numerical comparison.
	if not isinstance(val, list):
		val = str(val)
		if op == '=':
			if val == 'yes': return False
			# Boolean negation (no -> yes)
			if val == 'no':
				if not dry_run:
					node['val'] = 'yes'
				return True
			# Applies only to `num_*`, `has_*`, and `count_*` triggers.
			if key.startswith(('has_', 'num_', 'count_')):
				if is_decimal_re.match(val):
					if not dry_run:
						if val == '0':
							node['op'] = '>' # as they are always positive to be expect
						else:
							node['op'] = '!='
						return True
					return False # TODO True: it is actually valid, we just do not want NOR extaction with '!=' !?
				if val.startswith(('@','value:')):
					if not dry_run:
						node['op'] = '!='
						return True
					return False # TODO True: it is actually valid, we just do not want NOR extaction with '!=' !?
				# Special String Comparing Negation
				if key in SPECIAL_NEGATION_VALUES and val in SPECIAL_NEGATION_VALUES[key]:
					if not dry_run:
						if val == SPECIAL_NEGATION_VALUES[key][0]:
							node['op'] = '>'
						else:
							node['op'] = '<'
					return True
		elif op in negated_ops:
			if key.startswith(('has_', 'num_', 'count_')):
				if is_decimal_re.match(val):
					if not dry_run:
						if key.startswith(('num_', 'count_')):
							if val == '0' and op == '=':
								node['op'] = '>'
							elif val == '0' and op == '>':
								node['op'] = '='
							elif val == '1' and op == '>=':
								node['op'] = '='
								node['val'] = '0'
							elif val == '1' and op == '<':
								node['op'] = '>='
								node['val'] = '1'
							else:
								node['op'] = negated_ops[op]
						else:
							if val == '0' and op == '>':
								node['op'] = '='
							else:
								node['op'] = negated_ops[op]
					return True
				# Exclude SPECIAL_NEGATION_VALUES triggers
				if key in SPECIAL_NEGATION_VALUES and val in SPECIAL_NEGATION_VALUES[key]:
					return False
			if not dry_run:
				node['op'] = negated_ops[op]
			return True

	# Case 2: The node is a block trigger containing a specific key to negate.
	else:
		children = [c for c in val if c['type'] == 'node']
		# This is a "wide" search for a negatable leaf among direct children.
		for child in children:
			child_key = child.get('key')
			child_op = child.get('op')
			# Flip a numeric comparison child. 'amount' is the one blocks like
			# 'has_resource = { type = volatile_motes amount 0 }' use; the plain selector next
			# to it ('type = ...') is left untouched, only the comparison is negated
			# (02_scripted_triggers_federations.txt).
			if child_key in ('value', 'count', 'amount') and child_op in negated_ops:
				# print(f"FOUND COMPARISON CHILD NODE:\n{child_key} {child}") # DEBUG
				child_val = str(child.get('val', ''))

				if not dry_run:
					if key.startswith(('num_', 'count_')):
						if child_op == '=' and child_val == '0':
							child['op'] = '>'
						elif child_op == '>' and child_val == '0':
							child['op'] = '='
						elif child_op == '>=' and child_val == '1':
							child['op'] = '='
							child['val'] = '0'
						elif child_op == '<' and child_val == '1':
							child['op'] = '>='
							child['val'] = '1'
						else:
							child['op'] = negated_ops[child_op]
					else:
						child['op'] = negated_ops[child_op]
				# We do not want to extract if the result is != # The only exception is num_/count_ with value 0, which becomes >
				elif child_op == '=' and not (child_val == '0' and key.startswith(('num_', 'count_'))):
					return False # TODO True: it is actually valid, we just do not want NOR extaction with '!=' !?
				return True

		# --- RECURSIVE STEP ---
		# This is a "deep" search down a chain of single-child nodes.
		# Recurse only if there's a single child and the current node is just a wrapper.
		if len(children) == 1 and not key.startswith(TRIGGER_QUANTIFIER) and key not in NON_NEGATABLE_SCOPES and not _is_safe_nav_key(key):
			# Every scope is assumed to exist, so a scope block is walked into like any
			# other wrapper ('not(X and A)' becomes 'X and not A').
			return _negate_numerical_comparison_recursively(children[0], dry_run, guaranteed_scopes)

	return False

# --- Comment Formatter ---
def format_comment(val):
	if not val.startswith('##'):
		if len(val) > 1 and not val[1].isspace():
			return f"# {val[1:]}"
	return val

# --- 1. Tokenizer ---
def tokenize(text):
	# Captures: comments, quoted strings, operators, words, newlines

	# Added group 3: (@\[[\s\S]*?\]) to capture @[ ... ] blocks including newlines
	# Added group 4: ([[ ... ]]) to capture [[!parameter]] style blocks
	token_pattern = re.compile(r'(#.*)|("[^"]*")|(@\\?\[[^\]]+\])|(\[\[!?[^\]]*\])|(!=|>=|<=|[=\{\}<>!])|([^\s=\{\}<>!]+)|\n')

	tokens = []
	current_line = 1
	last_idx = 0
	for match in token_pattern.finditer(text):
		start, end = match.span()
		val = match.group(0)
		gap = text[last_idx:start]
		last_idx = end
		if val == '\n':
			current_line += 1
			continue
		t_type = ''
		if match.group(1): t_type = 'comment'; val = format_comment(match.group(1))
		elif match.group(2): t_type = 'str'; val = match.group(2)
		elif match.group(3):
			t_type = 'word' # Treat inline math as a value/word
			val = match.group(3)
			# Fix line counting if the math block spans multiple lines
			current_line += val.count('\n')
		elif match.group(4):
			t_type = 'word'
			val = match.group(4)
			current_line += val.count('\n')
		elif match.group(5): t_type = 'op'; val = match.group(5)
		elif match.group(6): t_type = 'word'; val = match.group(6)
		else: continue
		tokens.append({'type': t_type, 'val': val, 'line': current_line, 'pre': gap, 'start': start, 'end': end})
	return tokens

# --- 2. Parser ---
def parse(tokens, text):
	stack = []
	current_list = []
	i = 0
	preceding_comments_buffer = [] # Buffer for comments before a node

	while i < len(tokens):
		token = tokens[i]
		token_line = token['line']
		token_val = token['val']

		# --- START SWITCH BLOCK HANDLING ---
		if token['type'] == 'word' and token_val in RAW_BLOCKS:
			# Look ahead for `switch = {`
			op_idx = i + 1
			while op_idx < len(tokens) and tokens[op_idx]['type'] == 'comment':
				op_idx += 1

			if op_idx < len(tokens) and tokens[op_idx]['val'] == '=':
				brace_idx = op_idx + 1
				while brace_idx < len(tokens) and tokens[brace_idx]['type'] == 'comment':
					brace_idx += 1

				if brace_idx < len(tokens) and tokens[brace_idx]['val'] == '{':
					# This is a switch block. Find matching brace.
					brace_level = 1
					start_token = token
					end_token = None
					scan_idx = brace_idx + 1

					while scan_idx < len(tokens):
						scan_token = tokens[scan_idx]
						if scan_token['val'] == '{':
							brace_level += 1
						elif scan_token['val'] == '}':
							brace_level -= 1

						if brace_level == 0:
							end_token = scan_token
							break
						scan_idx += 1

					if end_token:
						# Found it. Create raw_block node.
						# The comments are already in current_list.
						# We just need to create our raw node and clear the buffer.
						preceding_comments_buffer = []

						raw_text = text[start_token['start']:end_token['end']]
						node = {'type': 'raw_block', 'val': raw_text, 'key': token_val}
						current_list.append(node)
						i = scan_idx + 1
						continue
		# --- END SWITCH BLOCK HANDLING ---

		def get_inline_comment_and_offset(current_idx, current_line_num):
			if current_idx + 1 < len(tokens):
				next_t = tokens[current_idx + 1]
				if next_t['type'] == 'comment' and next_t['line'] == current_line_num:
					return next_t['pre'] + next_t['val'], 1
			return None, 0

		if token['type'] == 'comment':
			# The parser drops blank lines, so a comment keeps whether one stood in front of it: the
			# comment run above a block is printed line for line, and the blanks *inside* the run are
			# what keeps a comment moved out of an opening brace in place on the next run.
			token['_blank_before'] = bool(i and tokens[i - 1]['line'] < token['line'] - 1)
			current_list.append(token)
			preceding_comments_buffer.append(token)
			i += 1; continue

		if token_val == "}":
			if not stack:
				# Auto-recover: skip the extra closing brace and continue
				print(f"[Logic Optimizer] Warning: Extra '}}' at line {token_line} — skipping", file=sys.stderr)
				i += 1; continue
			finished_list = current_list
			current_list = stack.pop()
			if current_list and current_list[-1].get('val') == 'PENDING_BLOCK':
				parent_node = current_list[-1]
				parent_node['val'] = finished_list
				# Capture raw text for switch nodes to allow length comparison later
				if parent_node.get('key') in HYBRID_RAW_BLOCKS and '_token_start' in parent_node:
					parent_node['_raw'] = text[parent_node['_token_start']:token['end']]

				cm, offset = get_inline_comment_and_offset(i, token_line)
				if cm:
					target = parent_node
					# A trailing comment after a run of closing braces on one line
					# (`... } } # comment`) refers to the innermost block, not the
					# outermost wrapper; push it inward through the block chain.
					if i > 0 and tokens[i - 1]['val'] == '}' and tokens[i - 1]['line'] == token_line:
						while (isinstance(target.get('val'), list) and target['val']
							   and target['val'][-1].get('type') == 'node'
							   and isinstance(target['val'][-1].get('val'), list)
							   and '_cm_close' not in target['val'][-1]):
							target = target['val'][-1]
					target['_cm_close'] = cm
					i += offset
			preceding_comments_buffer = [] # Clear buffer on closing brace
			i += 1; continue

		elif token_val == "{":
			if current_list and current_list[-1].get('val') == 'PENDING_BLOCK':
				cm, offset = get_inline_comment_and_offset(i, token_line)
				if cm:
					current_list[-1]['_cm_open'] = cm
					i += offset
			stack.append(current_list)
			current_list = []
			i += 1; continue

		else:
			is_key_op = False # Key followed by operator (=, <, >, etc.)
			is_key_block = False # Key followed immediately by { (e.g., hsv {)
			operator_found = "="
			next_idx = i + 1
			temp_idx = next_idx
			# --- Lookahead to determine structure ---
			while temp_idx < len(tokens):
				t = tokens[temp_idx]
				if t['type'] == 'comment': temp_idx += 1; continue

				if t['type'] == 'op':
					# Type 1: Key followed by operator (e.g., key = val)
					if t['val'] and t['val'] not in ['{', '}']:
						is_key_op = True
						operator_found = t['val']
						next_idx = temp_idx
						break

					# Type 2: Key followed immediately by block (e.g., hsv {)
					elif t['val'] == '{':
						is_key_block = True
						next_idx = temp_idx
						break

				break
				temp_idx += 1

			if is_key_op or is_key_block:

				# If followed by operator, the value starts at next_idx + 1
				if is_key_op:
					scan_idx = next_idx + 1

				# If followed by block, the value (block) starts at next_idx
				else: # is_key_block
					scan_idx = next_idx

				val_type = 'leaf'
				temp_idx = scan_idx

				# --- Lookahead to find actual Value/Block start (past any comments) ---
				while temp_idx < len(tokens):
					t = tokens[temp_idx]
					if t['type'] == 'comment': temp_idx += 1; continue

					# Found the target token index
					scan_idx = temp_idx
					if t['val'] == '{': val_type = 'block'
					break
					temp_idx += 1

				if val_type == 'block':
					# If it was an immediate block (hsv {), we set op to None/Empty
					op_for_node = operator_found if is_key_op else None

					node = {'key': token_val, 'op': op_for_node, 'val': 'PENDING_BLOCK', 'type': 'node', '_token_start': token['start']}
					if preceding_comments_buffer:
						node['_cm_preceding'] = [c['val'] for c in preceding_comments_buffer]
						preceding_comments_buffer = []
					current_list.append(node)
					i = scan_idx # Advance to '{'
					continue

				# Should only happen if is_key_op (e.g., key = val)
				elif is_key_op:
					val_token = tokens[scan_idx]

					# --- LOOKAHEAD FOR BLOCK ---
					# Check if a block follows the value token (e.g. hsv {)
					block_follows = False
					block_scan_idx = scan_idx + 1
					while block_scan_idx < len(tokens):
						t = tokens[block_scan_idx]
						if t['type'] == 'comment':
							block_scan_idx += 1
							continue
						if t['val'] == '{':
							block_follows = True
						break # Found next non-comment token

					if block_follows:
						node = {'key': token_val, 'op': operator_found, 'val_key': val_token['val'], 'val': 'PENDING_BLOCK', 'type': 'node', '_token_start': token['start']}
						if preceding_comments_buffer:
							node['_cm_preceding'] = [c['val'] for c in preceding_comments_buffer]
							preceding_comments_buffer = []
						current_list.append(node)
						i = block_scan_idx # Advance to '{'
						continue

					# --- ORIGINAL LOGIC FOR SIMPLE KEY-VALUE ---
					node = {'key': token_val, 'op': operator_found, 'val': val_token['val'], 'type': 'node'}
					if preceding_comments_buffer:
						node['_cm_preceding'] = [c['val'] for c in preceding_comments_buffer]
						preceding_comments_buffer = []
					cm, offset = get_inline_comment_and_offset(scan_idx, val_token['line'])
					if cm:
						node['_cm_inline'] = cm
						scan_idx += offset
					current_list.append(node)
					i = scan_idx + 1
					continue

			# If neither operator nor block follows immediately, treat as standalone (existing logic)
			else:
				node = {'key': token_val, 'val': None, 'type': 'node'}
				if preceding_comments_buffer:
					node['_cm_preceding'] = [c['val'] for c in preceding_comments_buffer]
					preceding_comments_buffer = []
				cm, offset = get_inline_comment_and_offset(i, token_line)
				if cm:
					node['_cm_inline'] = cm
					i += offset
				current_list.append(node)
			i += 1; continue
		i += 1

	if stack:
		# Auto-recover: synthesize missing closing braces for each remaining level
		missing_count = len(stack)
		print(f"[Logic Optimizer] Warning: Missing {missing_count} closing '}}' brace(s) at end of file — auto-closing", file=sys.stderr)
		while stack:
			finished_list = current_list
			current_list = stack.pop()
			if current_list and current_list[-1].get('val') == 'PENDING_BLOCK':
				parent_node = current_list[-1]
				parent_node['val'] = finished_list
				if WITH_VFIX:
					# Mark the closing brace this recovery had to invent.
					parent_node['_cm_close'] = parent_node.get('_cm_close', '') + ' # Vfix'
				# Capture raw text for switch nodes (estimate using end of text)
				if parent_node.get('key') in HYBRID_RAW_BLOCKS and '_token_start' in parent_node:
					parent_node['_raw'] = text[parent_node['_token_start']:len(text)]

	return current_list

# --- 3. Node Fingerprint & Equality ---
def _scalar_key(value):
	"""The comparable form of a scalar value: a quoted token is the token it quotes.

	'has_trait = "trait_mechanical"' and 'has_trait = trait_mechanical' are the same trigger -
	the quotes are only token delimiters - so every rule that looks for a leaf two branches
	share, or for the negation of one, has to see them as equal. Without that the OR in
	'crisis_events_3.txt' (line 601 quoted, line 609 bare) never exposes the leaf the branches
	have in common and cannot be factored. Only one pair of surrounding quotes is dropped, and
	only around text that could have been written unquoted: a value with a space or a further
	quote inside keeps them ('"a b"', '"he said \"x\""').
	"""
	text = str(value)
	if len(text) > 1 and text[0] == '"' and text[-1] == '"':
		inner = text[1:-1]
		if inner and '"' not in inner and not any(ch.isspace() for ch in inner):
			return inner
	return text


def _node_fingerprint(node):
	"""
	Compute a hashable fingerprint tuple for fast equality pre-checks.
	Result is cached on the node as _fp for subsequent calls.
	"""
	if '_fp' in node:
		return node['_fp']

	t = node.get('type')
	if t == 'comment':
		fp = (t, node.get('val', ''))
	elif t == 'raw_block':
		fp = (t, node.get('key', ''), node.get('val', ''))
	elif t == 'node':
		val = node.get('val')
		if isinstance(val, list):
			child_fps = tuple(_node_fingerprint(c) for c in val if c.get('type') == 'node')
			fp = (t, node.get('key', ''), node.get('op', ''), node.get('val_key', ''), child_fps)
		else:
			fp = (t, node.get('key', ''), node.get('op', ''), _scalar_key(val))
	else:
		fp = (t,)
	node['_fp'] = fp
	return fp

def _clear_fingerprints(node_list):
	"""Recursively clear cached fingerprints from a node tree (call between optimization passes)."""
	for node in node_list:
		node.pop('_fp', None)
		if node.get('type') == 'node' and isinstance(node.get('val'), list):
			_clear_fingerprints(node['val'])

def nodes_are_equal(n1, n2):
	"""Check structural equality. Uses fingerprint fast-path, falls back to deep comparison."""
	if n1 is n2:
		return True
	if n1['type'] != n2['type']:
		return False
	if n1['type'] == 'comment':
		return n1['val'] == n2['val']
	if n1.get('key') != n2.get('key'):
		return False
	if n1.get('op') != n2.get('op'):
		return False
	v1, v2 = n1.get('val'), n2.get('val')
	if isinstance(v1, list) and isinstance(v2, list):
		# Fast-path: compare fingerprints first
		fp1 = _node_fingerprint(n1)
		fp2 = _node_fingerprint(n2)
		if fp1 != fp2:
			return False
		# Fingerprints match — still need structural verification
		c1 = [x for x in v1 if x['type'] == 'node']
		c2 = [x for x in v2 if x['type'] == 'node']
		if len(c1) != len(c2):
			return False
		for i in range(len(c1)):
			if not nodes_are_equal(c1[i], c2[i]):
				return False
		return True
	# A leaf's value is compared in its comparable form too, so a node that quotes its value and
	# one that does not are the same trigger ('_scalar_key'). Raw blocks are script text and keep
	# the comparison exact.
	if v1 == v2:
		return True
	if n1['type'] == 'node' and isinstance(v1, str) and isinstance(v2, str):
		return _scalar_key(v1) == _scalar_key(v2)
	return False

def _split_single_item_logic(node):
	"""'AND = { X }' / 'OR = { X }' / 'this = { X }' holds one script node, so it is that node.

	Returns the children to splice in place of the block (comments included, with the block's
	own brace comments carried onto the survivor), or None when the block is not a single-item,
	single-script logic block.

	The same rule runs in two places: where the block sits in a node list, and - before the
	if/else fold looks at an OR - on the OR's arms, because factoring a shared leaf out of two
	AND arms can empty one of them down to 'AND = { NOT S }'. Left wrapped, the OR still looks
	like 'two AND blocks' to that fold and gets spelled as a conditional; unwrapped it reduces
	to a NAND in the pass the OR block itself runs.
	"""
	if node.get('key') not in ('AND', 'OR', 'this'):
		return None
	if not isinstance(node.get('val'), list):
		return None
	children_nodes = [n for n in node['val'] if n['type'] == 'node']
	if len(children_nodes) != 1:
		return None
	new_children = []
	cm_open = node.get('_cm_open')
	if cm_open:
		new_children.append({'type': 'comment', 'val': cm_open.strip()})
	cm_close = node.get('_cm_close')
	if cm_close:
		new_inline = children_nodes[0].get('_cm_inline', '')
		children_nodes[0]['_cm_inline'] = new_inline + cm_close
	new_children.extend(node['val'])
	return new_children



# Helper for extracting common factors from AND children
def _extract_common_and_children(and_children_nodes):
	common_nodes = []
	if not and_children_nodes:
		return common_nodes, []

	# Collect node-lists per child block and their fingerprint sets
	per_block_nodes = []
	per_block_fp_sets = []
	for child_block in and_children_nodes:
		nodes = [n for n in child_block['val'] if n['type'] == 'node']
		per_block_nodes.append(nodes)
		per_block_fp_sets.append({_node_fingerprint(n): n for n in nodes})

	# Find fingerprints present in EVERY block (intersection)
	if not per_block_fp_sets:
		return common_nodes, []

	common_fps = per_block_fp_sets[0].keys()
	for fp_set in per_block_fp_sets[1:]:
		common_fps = common_fps & fp_set.keys()
		if not common_fps:
			break

	# Verify candidates via full equality check and collect. The candidates are walked in the
	# first block's own order: 'common_fps' is a set, and iterating that would order the leaves by
	# hash, which differs from process to process (Python randomizes string hashing) - a formatter
	# cannot afford that, the same input has to come out as the very same text.
	checked = set()
	for candidate in per_block_nodes[0]:
		fp = _node_fingerprint(candidate)
		if fp not in common_fps or fp in checked:
			continue
		checked.add(fp)
		# Verify candidate is indeed present in all other blocks (guard against hash collision)
		verified = True
		for fp_set in per_block_fp_sets[1:]:
			other_node = fp_set.get(fp)
			if other_node is None or not nodes_are_equal(candidate, other_node):
				verified = False
				break
		if verified:
			common_nodes.append(candidate)

	# Remove common nodes from children (shallow rebuild instead of deepcopy)
	common_fp_set = {_node_fingerprint(n) for n in common_nodes}
	modified_and_children = []
	for child_block in and_children_nodes:
		new_val = [c for c in child_block['val']
				   if c['type'] == 'comment'
				   or _node_fingerprint(c) not in common_fp_set
				   or not any(nodes_are_equal(c, common) for common in common_nodes)]
		modified_and_children.append(dict(child_block, val=new_val))

	return common_nodes, modified_and_children

# The same question one level down: what an AND-shaped rule can read a branch as. The always-on
# NOR merging writes 'AND = { a NOT = { b } }' as 'NOR = { not-a b }', so a branch that factored on
# one pass carries a NOR on the next and became invisible to the three rules that want AND arms -
# the hoist, '_factor_or_ands' and '_or_to_if_else'. These helpers read a NOR arm as the
# conjunction
# it is ('not a and not b') without rewriting anything: a rule that applies builds its result from
# the view, one that does not leaves the arm exactly as it came in ('infernals_1_events.txt'
# infernals.25, 'marauder_events.txt' marauder.4).
def _negated_node(node):
	"""The negation of 'node', in the shortest form the tool already writes.

	A comparison or a '= no' leaf flips to its positive form ('planet_devastation < 15' becomes
	'planet_devastation >= 15', what the negation machinery writes), anything else is wrapped in a
	'NOT' block. The node itself is never touched - the result belongs to a rewritten tree.
	"""
	flipped = copy.deepcopy(node)
	if not isinstance(flipped.get('val'), list):
		if _negate_numerical_comparison_recursively(flipped):
			flipped.pop('_fp', None)
			return flipped
		# 'x = yes' is negated by 'x = no' - the pair '_is_negation' and '_positive_form_of' read
		# as one, so a view of a NOR holding 'x = yes' compares equal to an arm writing 'x = no'.
		if flipped.get('op') == '=' and str(flipped.get('val')).lower() == 'yes':
			flipped['val'] = 'no'
			flipped.pop('_fp', None)
			return flipped
	return {'key': 'NOT', 'op': '=', 'val': [node], 'type': 'node'}


def _not_node(children):
	"""A negation of 'children', spelled in the shape that says it.

	One child is a 'NOT' ('not(A)'); several are a 'NAND', because a block of conditions is
	implicitly AND'd, so negating it negates the conjunction - which is exactly what 'NAND'
	reads. The tool only ever writes a multi-child statement here, never through 'NOT': an
	author's multi-child 'NOT' means 'none of' and is spelled 'NOR' ('_fold_not_shapes'), so
	a 'NOT' with several children created by the tool would be read back as the opposite
	statement on the next pass. A negation the tool creates is unambiguous and says 'NAND'.
	"""
	node_children = [c for c in children if c.get('type') == 'node']
	return {'key': 'NOT' if len(node_children) == 1 else 'NAND', 'op': '=',
		'val': children, 'type': 'node'}


def _negated_conjuncts(nor_node):
	"""The negated children of a NOR node: 'NOR = { a b }' read as 'not a and not b'."""
	return [_negated_node(c) for c in nor_node.get('val', []) if c.get('type') == 'node']


def _is_open_nor(node):
	"""True for a NOR whose children are all script - reading it as its negated children loses
	nothing. A NAND is never one: 'not(a and b)' is disjunctive, so it offers no conjunction."""
	return (isinstance(node, dict) and node.get('type') == 'node'
		and str(node.get('key', '')) == 'NOR' and node.get('op') == '='
		and isinstance(node.get('val'), list)
		and all(c.get('type') == 'node' for c in node['val']))


def _conjunctive_view(arm, expand=False):
	"""The children an AND-shaped rule reads, or None when the arm has no conjunctive reading.

	'AND = { a b }' answers its own children, comments included. 'NOR = { a b }' means 'not a and not
	b', so it answers the negation of each child - exactly the 'AND = { a NOT = { b } }' the NOR merging
	started from. 'NAND' is not conjunctive ('not(a and b)' is an OR) and answers None, and so does a
	NOR holding anything but script and comments (a raw block is not a negation). A comment keeps its
	place in the answer, so it rides along into whatever the arm becomes, like an AND arm's do.

	'expand' asks for one level deeper: every nested NOR in the answer is replaced by its own
	negated children, so a leaf that only exists inside one becomes visible - that is the leaf
	'story_events.txt' story.2 shares ('not has_ethic = ...' inside the first arm's NOR, at the top
	of the second arm's). It costs a second walk over the arm, so it is off by default and only
	asked for when the shallow comparison found nothing ('_has_nested_nor').
	"""
	if not isinstance(arm, dict) or arm.get('op') != '=' or not isinstance(arm.get('val'), list):
		return None
	key = str(arm.get('key', ''))
	if key == 'AND':
		children = list(arm['val'])
	elif key == 'NOR':
		if any(c.get('type') not in ('node', 'comment') for c in arm['val']):
			return None
		children = [c if c.get('type') == 'comment' else _negated_node(c) for c in arm['val']]
	else:
		return None
	if not expand:
		return children
	expanded = []
	for child in children:
		expanded.extend(_negated_conjuncts(child) if _is_open_nor(child) else [child])
	return expanded


def _has_nested_nor(views):
	"""True when a view holds a NOR that '_conjunctive_view(expand=True)' could open up.

	Comparing the expanded readings is a second pass over every arm, so it is worth it only when
	there is something to expand."""
	return any(_is_open_nor(child) for view in views for child in view)


def _without_conjunct(children, target):
	"""'children' with 'target' taken out - from the list, or from a NOR that asserts it.

	'target' is what the expanded reading of an arm showed: one of its own children, or the
	negation of a child of a nested NOR ('NOR = { a b }' asserts 'not a and not b'). Removing it
	from the NOR leaves the other negations; a single one of those is a plain 'NOT = { x }' and
	none drops the conjunct altogether. Returns None when the target is nowhere in the list, so
	the caller can skip that pair instead of duplicating the condition.
	"""
	out = []
	removed = False
	for child in children:
		# Identity first, then equality: the target may come from an expanded reading, which
		# builds a fresh node for every negated leaf, so 'child is target' rarely holds.
		if not removed and (child is target or nodes_are_equal(child, target)):
			removed = True
			continue
		if not removed and _is_open_nor(child):
			for leaf in child['val']:
				if not nodes_are_equal(_negated_node(leaf), target):
					continue
				remaining = [c for c in child['val'] if c is not leaf]
				if remaining:
					if len(remaining) == 1:
						one = {'key': 'NOT', 'op': '=', 'val': remaining, 'type': 'node'}
						_attach_comments(one, child)
						out.append(one)
					else:
						out.append(dict(child, val=remaining))
				removed = True
				break
			if removed:
				continue
		out.append(child)
	return out if removed else None


def _conjunctive_block(arm, view):
	"""The block '_extract_common_and_children' factors: the arm itself while the view is its own
	children (its brace and trailing comments survive), a stand-in carrying them otherwise."""
	if (str(arm.get('key', '')) == 'AND' and isinstance(arm.get('val'), list)
			and len(view) == len(arm['val']) and all(a is b for a, b in zip(view, arm['val']))):
		return arm
	block = {'key': 'AND', 'op': '=', 'val': view, 'type': 'node'}
	for meta in ('_cm_open', '_cm_inline', '_cm_close'):
		if arm.get(meta):
			block[meta] = arm[meta]
	return block


# Companion of the helper above: the same factoring, but kept *inside* the OR.
def _factor_or_ands(or_children):
	"""'OR = { AND = {A B C} AND = {A B D} }' becomes 'AND = {A B OR = {C D}}'.

	Plain distributivity, so unlike hoisting the common leaves into the surrounding list it
	holds wherever the OR sits - in a conjunctive list, but also inside an OR/NOR/NOT or a
	counted list, where the other helper's guard correctly refuses to hoist. That is the shape
	the implication rewrite leaves behind when its limit was a NOR of two ANDs sharing their
	scope leaves, e.g. 'subject_can_do_diplomacy_but_not_vote' in 00_agreement_term_values.txt:
	'OR = { NOT = { owner? target? (r1 or r2) } NOT = { agreement_preset = preset_tributary } }'.

	A branch the commons leave empty is 'true' ('X or true' is true), so the whole OR collapses
	onto the common leaves - absorption. Returns the new child list and whether anything moved;
	the caller runs another pass, which factors a nested pair of its own.
	"""
	# AND arms only, deliberately: a NOR arm reads as a conjunction too ('_conjunctive_view'), and
	# factoring through it gave the *opposite* of what this helper is for - 'AND = { A OR = { B C } }'
	# came back out as two arms repeating A ('crisis_events_2.txt' line 2305). The hoist above
	# takes NOR arms, which is where they pay off ('marauder_events.txt' marauder.4).
	and_blocks = [c for c in or_children if c.get('key') == 'AND' and isinstance(c.get('val'), list)]
	if len(and_blocks) < 2:
		return or_children, False

	common_nodes, modified_blocks = _extract_common_and_children(and_blocks)
	if not common_nodes:
		return or_children, False

	# A comment describes the branch it sits on, so it travels with that branch into the nested
	# OR: the inline one on the brace ('AND = { # why ...'), the comment lines right in front of
	# the block, and the trailing one after its closing brace.
	leading = {}
	pending = []
	for child in or_children:
		if child.get('type') == 'comment':
			pending.append(child)
			continue
		if any(child is block for block in and_blocks):
			leading[id(child)] = list(pending)
		pending = []
	moved_comment_ids = {id(c) for comments in leading.values() for c in comments}

	remaining = []
	leftovers = []
	vacuous = False
	for index, block in enumerate(modified_blocks):
		# Own comments of the branch in front of it. 'modified_blocks' entries are copies, so the
		# comments are looked up on the block this one came from.
		branch_comments = list(leading.get(id(and_blocks[index]), []))
		has_nodes = any(n['type'] == 'node' for n in block['val'])
		keeps_block = has_nodes and len(block['val']) != 1
		close = block.get('_cm_close')
		if not keeps_block:
			# The block itself goes away, so its brace comment has to be kept as a comment line.
			inline = block.get('_cm_open')
			if inline:
				branch_comments.append({'type': 'comment', 'val': inline.strip()})
		if not has_nodes:
			# Everything in this branch was common: the branch is true, keep only its comments.
			vacuous = True
			leftovers.extend(branch_comments)
			leftovers.extend(c for c in block['val'] if c['type'] == 'comment')
			if close:
				leftovers.append({'type': 'comment', 'val': close.strip()})
			continue
		if keeps_block:
			# The block survives, so it keeps its own brace and trailing comments; only the
			# comment lines written in front of it have to travel along.
			remaining.extend(branch_comments)
			remaining.append(block)
			continue
		# A single leaf needs no AND of its own - its comments go in front of the leaf.
		remaining.extend(branch_comments)
		remaining.append(block['val'][0])
		if close:
			remaining.append({'type': 'comment', 'val': close.strip()})

	merged_val = list(common_nodes) + leftovers
	if not vacuous:
		merged_val.append({'key': 'OR', 'op': '=', 'val': remaining, 'type': 'node'})
	merged = {'key': 'AND', 'op': '=', 'val': merged_val, 'type': 'node'}

	new_children = []
	placed = False
	for child in or_children:
		if id(child) in moved_comment_ids:
			# The comment moved into the nested OR, in front of the branch it describes.
			continue
		if any(child is block for block in and_blocks):
			if not placed:
				new_children.append(merged)
				placed = True
			# the other AND blocks are folded into 'merged' - drop them here
		else:
			new_children.append(child)
	return new_children, True

# --- 4. Lowercase Keys ---
def lowercase_keys(node_list):
	"""
	Recursively iterates through the node tree and converts specific keys
	(scopes, commands) to lowercase.
	WARNING: some of these are used as casesentive PARAMETER
	"""
	changed = False
	for node in node_list:
		if node['type'] == 'node':
			is_block = isinstance(node.get('val'), list)
			if 'key' in node:
				original_key = node['key']
				# A safe-navigation guard names the same scope: 'ROOT? = { .. }' has to be seen as
				# 'ROOT', or the revert rule spells the guard back as 'exists = ROOT' +
				# 'ROOT = { .. }' and only the *next* run lowercased that ('00_rules.txt' in
				# 'revert' mode, which is why the file was never a fixpoint there).
				probe = original_key[:-1] if original_key.endswith('?') else original_key
				if probe in KEYWORDS_TO_LOWER or probe.endswith(KEYWORDS_TO_LOWER_END) or probe.startswith(KEYWORDS_TO_LOWER_START) or (is_block and probe in KEYWORDS_TO_LOWER_LIST):
					lower_key = original_key.lower()
					if original_key != lower_key:
						node['key'] = lower_key
						changed = True
			# if 'val_key' in node: TODO TEST
			#     original_val_key = node['val_key']
			#     if original_val_key in VAL_KEYWORDS_TO_LOWER or original_val_key in KEYWORDS_TO_LOWER or original_key.endswith(KEYWORDS_TO_LOWER_END):
			#         lower_val_key = original_val_key.lower()
			#         if original_val_key != lower_val_key:
			#             node['val_key'] = lower_val_key
			#             changed = True

			if is_block:
				child_changed = lowercase_keys(node['val'])
				if child_changed:
					changed = True

	return changed

# --- 5. Uppercase Keys ---
def uppercase_keys(node_list):
	"""
	Recursively iterates through the node tree and converts specific keys
	(logical operators) to uppercase.
	"""
	changed = False
	for node in node_list:
		if node['type'] == 'node':
			# Check and uppercase the key if it's a logical operator that is a block
			if 'key' in node and isinstance(node.get('val'), list):
				original_key = node['key']
				upper_key = original_key.upper()
				if upper_key in KEYWORDS_TO_UPPER and original_key != upper_key:
					node['key'] = upper_key
					changed = True

			# Always recurse into children if they exist
			if isinstance(node.get('val'), list):
				child_changed = uppercase_keys(node['val'])
				if child_changed:
					changed = True
	return changed

# --- 6. Lowercase Yes/No Values ---
def lowercase_yes_no_values(node_list):
	"""
	Recursively iterates through the node tree and converts 'yes' and 'no' values to lowercase.
	"""
	changed = False
	for node in node_list:
		if node['type'] == 'node':
			val = node.get('val')
			# Recurse into nested blocks (if val is a list of nodes)
			if isinstance(val, list):
				child_changed = lowercase_yes_no_values(node['val'])
				if child_changed:
					changed = True
			elif val in VAL_KEYWORDS_TO_LOWER:
				# print(f"ORIGINAL_VAL_KEY {val}: {node}") DEBUG
				node['val'] = val.lower()
				changed = True

	return changed

# --- 7. Optimize ---
def _amount_comparisons_are_negations(a, b):
	"""'amount = 1' against 'amount != 1' - the same count asked about the complementary way."""
	opposites = {('=', '!='), ('!=', '='), ('>=', '<'), ('<', '>='), ('>', '<='), ('<=', '>')}
	if str(a.get('key', '')) != 'amount' or str(b.get('key', '')) != 'amount':
		return False
	if str(a.get('val')) != str(b.get('val')):
		return False
	return (str(a.get('op')), str(b.get('op'))) in opposites


def _opposite_calc_true_if_counts(a, b):
	"""True for two 'calc_true_if' blocks that differ only in how many members must be true.

	'calc_true_if = { amount = 1 A B }' and 'calc_true_if = { amount != 1 A B }' hold over the
	same members and are exact opposites, which is what lets the second one of a chain drop its
	limit. Everything but the 'amount' comparison has to match.
	"""
	ca = [c for c in a.get('val', []) if c.get('type') == 'node']
	cb = [c for c in b.get('val', []) if c.get('type') == 'node']
	if len(ca) != len(cb) or len(ca) < 2:
		return False
	flipped = 0
	for first, second in zip(ca, cb):
		if nodes_are_equal(first, second):
			continue
		if _amount_comparisons_are_negations(first, second):
			flipped += 1
			continue
		return False
	return flipped == 1


def _is_negation(n1, n2):
	# Internal helper to check for negation, with recursion guard
	def _is_negation_recursive(node1, node2, depth=0):
		if depth > 10: return False # Guard against deep recursion
		if node1['type'] != 'node' or node2['type'] != 'node':
			return False

		# Case 1: simple 'yes'/'no' toggle
		if node1.get('key') == node2.get('key') and node1.get('op') == node2.get('op') and node1.get('op') == '=':
			if node1.get('val') == 'yes' and node2.get('val') == 'no':
				return True
			if node1.get('val') == 'no' and node2.get('val') == 'yes':
				return True

		# Case 2: one is NOT block of the other
		if node1.get('key') == 'NOT' and isinstance(node1.get('val'), list):
			not_children = [c for c in node1.get('val', []) if c['type'] == 'node']
			if len(not_children) == 1 and nodes_are_equal(not_children[0], node2):
				return True

		if node2.get('key') == 'NOT' and isinstance(node2.get('val'), list):
			not_children = [c for c in node2.get('val', []) if c['type'] == 'node']
			if len(not_children) == 1 and nodes_are_equal(not_children[0], node1):
				return True

		# Case 4: two 'calc_true_if' blocks over the same members that ask the count the
		# complementary way ('amount = 1' vs 'amount != 1'). The members are the whole
		# condition there, so the amount comparison alone decides they are opposites.
		if (str(node1.get('key', '')) == 'calc_true_if' and str(node2.get('key', '')) == 'calc_true_if'
				and _opposite_calc_true_if_counts(node1, node2)):
			return True

		# Case 3: one is `A = { B = yes }` and other is `A = { B = no }`
		if node1.get('key') == node2.get('key') and isinstance(node1.get('val'), list) and isinstance(node2.get('val'), list):
			 n1_children = [c for c in node1.get('val', []) if c['type'] == 'node']
			 n2_children = [c for c in node2.get('val', []) if c['type'] == 'node']
			 if len(n1_children) == 1 and len(n2_children) == 1:
				 if _is_negation_recursive(n1_children[0], n2_children[0], depth + 1):
					 return True
		return False
	return _is_negation_recursive(n1, n2)

def _limits_are_negations(a, b):
	"""True when two 'limit' child lists are logical opposites.

	Each list holds the node children of a 'limit = { ... }' block, whose entries are
	implicitly ANDed. The formatter is deliberately aggressive about scopes - every scope is
	treated as existing - so 'from = { NOT = { X } }' counts as the opposite of
	'from = { X }', which '_is_negation' already accepts for the single-condition case.
	"""
	a = [n for n in a if n.get('type') == 'node']
	b = [n for n in b if n.get('type') == 'node']
	if not a or not b:
		return False
	if len(a) == 1 and len(b) == 1:
		return _is_negation(a[0], b[0])
	# Multi-condition limit (implicit AND): one side must be a single block negating the whole
	# of the other side. That is 'NAND = { A B }', the negation of 'A AND B'. A 'NOT' states
	# the negation of a single statement only - with several children it says 'none of them'
	# (the NOR spelling, see '_fold_not_shapes'), which is not the opposite of the conjunction.
	def _not_wraps(wrapper, target):
		if len(wrapper) != 1 or not isinstance(wrapper[0].get('val'), list):
			return False
		key = wrapper[0].get('key')
		if key not in ('NOT', 'NAND'):
			return False
		inner = [n for n in wrapper[0]['val'] if n.get('type') == 'node']
		if not (len(inner) == len(target) and all(nodes_are_equal(x, y) for x, y in zip(inner, target))):
			return False
		return key == 'NAND' or len(target) == 1
	return _not_wraps(a, b) or _not_wraps(b, a)

def _is_safe_nav_key(key):
	# 'scope? = { ... }' means 'exists = scope AND scope = { ... }': the existence
	# guard is part of the expression, so a negation must never be pushed into
	# (or through) such a node.
	return str(key).endswith('?')

def _is_negation_node(node):
	if node['type'] != 'node':
		return False
	is_block = isinstance(node.get('val'), list)
	key = node.get('key')
	if key in NON_NEGATABLE_SCOPES:
		# Control flow is never a negation, however negated its body is: 'else = { NOT = { c } }'
		# recursed into its single child and read as one, so a NOR merge could swallow the branch
		# ('crisis_events_1.txt', where an OR fold leaves an else in front of two negations).
		return False
	if _is_safe_nav_key(key):
		# 'scope? = { ... }' means 'exists AND ...', so negating it is not just flipping
		# the inner value - it must never take part in negation merging (NOR/NAND).
		return False
	if key in NEGATION_LOGIC_KEYS and is_block:
		# 'NOT = { X? = { C } }' included: it negates 'E and C' as a whole, which is exactly a
		# NAND child, so it may merge - its positive form is its child list (_positive_form_of).
		return True

	op = node.get('op')
	val = node.get('val')
	if op == '=' and val == 'no':
		return True
	if op == '!=':
		return True
	if key == 'count' and op == '=' and val == '0':
		return True

	# To handle nested negations like `A = { B = no }`
	if is_block:
		if key.startswith('any_'): # key in ('trigger', 'limit') or
			return False
		children_nodes = [n for n in node.get('val') if n['type'] == 'node']
		if len(children_nodes) == 1:
			child = children_nodes[0]
			child_key = child.get('key')
			if not child_key in NON_NEGATABLE_SCOPES and not child_key.startswith('any_') and not _is_safe_nav_key(child_key):
				return _is_negation_node(child)
	return False

def _attach_comments(target, source):
	"""Fold source's own comments into target - the node source was unwrapped into.

	A NAND/NOR/NOT that loses its wrapper keeps its comments: a block takes them through
	'_cm_open', a leaf through '_cm_inline'. A target that already carries the comment (a
	copy of the node itself, or content that was moved along) is left alone.
	"""
	for meta in ('_cm_open', '_cm_inline', '_cm_close'):
		text = source.get(meta)
		if not text or _carries_comment([target], text):
			continue
		if isinstance(target.get('val'), list):
			target['_cm_open'] = target.get('_cm_open', '') + text
		else:
			target['_cm_inline'] = target.get('_cm_inline', '') + text


def _carry_branch_comments(target, source):
	"""Move the comments of a branch onto the node that branch is rewritten into.

	'AND = { # why ...' keeps '# why' on the 'if' it becomes. Everything but the trailing
	comment goes through '_attach_comments'; a comment after the closing brace of the branch
	stays trailing, so it lands on '_cm_close' instead of on the opening brace.
	"""
	close = source.get('_cm_close')
	_attach_comments(target, {k: v for k, v in source.items() if k != '_cm_close'})
	if close and not _carries_comment([target], close):
		target['_cm_close'] = target.get('_cm_close', '') + close


def _get_positive_form(node, guaranteed_scopes=None):
	"""Positive form of a negation node, keeping the node's own comments.

	The comments are put on the first node of the result; when there is none (the positive
	form is only comments) they are kept as comment nodes right in front of it - a comment
	must never go missing just because the node it sat on was unwrapped.
	"""
	result = _positive_form_of(node, guaranteed_scopes)
	target = next((n for n in result if n.get('type') == 'node'), None)
	if target is not None:
		_attach_comments(target, node)
	else:
		for meta in ('_cm_open', '_cm_inline', '_cm_close'):
			text = node.get(meta)
			if text and not _carries_comment(result, text):
				result = [{'type': 'comment', 'val': text.strip()}] + result
	return result


def _positive_form_of(node, guaranteed_scopes=None):
	# Positive form of NOT { A } is [A], and of a multi-child NOT it is the OR of the children:
	# 'NOT = { a b }' says 'none of them', which is the NOR statement (a NOT takes one
	# statement - see the wiki note quoted in '_fold_not_shapes'), so its positive form is
	# 'a OR b'. Handing out the children as a list would read the block as 'not(a and b)' -
	# the opposite statement - and a merge then writes 'X = { a b }' where the file said
	# 'none of', dropping the 'exactly one of them' case ('00_opinion_modifiers.txt',
	# 'triggered_opinion_xenophilia'). A '?' child is fine either way: it already means
	# 'exists and C', so the NAND child 'X? = { C }' means 'E and C' - exactly what a single
	# child NOT negates. (Negating a '?' block *into* the block is the thing that must never
	# happen; that lives in the NOT handling, guarded by _is_safe_nav_key.)
	if node.get('key') == 'NOT':
		children = [c for c in node.get('val', []) if c.get('type') == 'node']
		if len(children) > 1:
			return [{'key': 'OR', 'op': '=', 'val': node.get('val', []), 'type': 'node'}]
		return node.get('val', [])
	# Positive form of NOR {A B} is OR {A B}
	if node.get('key') == 'NOR':
		children = [c for c in node.get('val', []) if c['type'] == 'node']
		if len(children) > 1:
			return [{'key': 'OR', 'op': '=', 'val': node.get('val', []), 'type': 'node'}]
		else:
			return node.get('val', [])
	# Positive form of NAND {A B} is AND {A B}
	if node.get('key') == 'NAND':
		return [{'key': 'AND', 'op': '=', 'val': node.get('val', []), 'type': 'node'}]

	new_node = copy.deepcopy(node)

	# Handle numerical comparisons and boolean
	if _negate_numerical_comparison_recursively(new_node, guaranteed_scopes=guaranteed_scopes):
		return [new_node]

	# Positive form of A = { B = { C = no } } is A = { B = { C = yes } }
	if isinstance(node.get('val'), list):
		children_nodes = [n for n in node.get('val') if n['type'] == 'node']
		if len(children_nodes) == 1:
			child = children_nodes[0]
			if child.get('key') == 'NOR':
				positive = _get_positive_form(child, guaranteed_scopes)
				if not positive:
					# Never hand out a node with an empty body: the NOR/NAND merges
					# extend their child list with this, so an empty list would drop
					# the condition from the output without a trace.
					return []
				if len(positive) == 1 and positive[0].get('key') == 'OR':
					# The NOR positive form already is the OR - do not wrap it again, or
					# the extra level has to be hoisted away again further down.
					new_node['val'] = positive
				else:
					new_node['val'] = [{'key': 'OR', 'op': '=', 'val': positive, 'type': 'node'}]
				return [new_node]
			else:
				positive = _get_positive_form(child, guaranteed_scopes)
				if not positive:
					return []
				new_node['val'] = positive
				return [new_node]
	return []

def _has_keys_deep(nodes, target_keys):
	for n in nodes:
		if n['type'] != 'node': continue
		if n.get('key') in target_keys:
			return True
		if isinstance(n.get('val'), list):
			if _has_keys_deep(n['val'], target_keys):
				return True
	return False

def _has_text(node):
	if isinstance(node.get('val'), list):
		for child in node['val']:
			if child.get('type') == 'node' and child.get('key') == 'text':
				return True
	return False

def _scope_context_for_key(key, inherited):
	"""Context of a key's children: 'trigger', 'effect' or the inherited value."""
	key_str = str(key)
	key_low = key_str.lower()
	if key_str in TRIGGER_CONTEXT_SCOPES or key_str.startswith(TRIGGER_QUANTIFIER) or key_low.endswith('trigger'):
		return 'trigger'
	if key_low in EFFECT_CONTEXT_SCOPES or key_low.startswith(EFFECT_QUANTIFIER) or key_low.endswith('effect') or key_low.startswith('on_'):
		return 'effect'
	return inherited


def _tree_has_safe_nav(nodes):
	"""True if the tree already uses the 4.4+ 'scope? = { ... }' syntax."""
	for node in nodes:
		if node.get('type') == 'node' and _is_safe_nav_key(node.get('key', '')):
			return True
		if isinstance(node.get('val'), list) and _tree_has_safe_nav(node['val']):
			return True
	return False


def _resolve_safe_navigation_mode(tree):
	"""Which safe navigation pass to run for this document: 'fold', 'revert' or 'ignore'."""
	mode = SAFE_NAVIGATION_MODE
	if mode is None:
		# Nothing configured explicitly: keep the historic behaviour driven by
		# configure_for_stellaris_version() / the legacy --use-safe-navigation flag.
		return 'fold' if USE_SAFE_NAVIGATION else 'revert'
	if mode == 'auto':
		# Mirror the file's own style: fold files that already use safe navigation and leave
		# the rest untouched (there is nothing to revert in a pre-4.4 file anyway).
		return 'fold' if _tree_has_safe_nav(tree) else 'ignore'
	return mode


def _tree_has_modern_calc_true_if(nodes, depth=0):
	"""True when the document already uses 'calc_true_if' with an explicit comparator.

	'amount = 1' only means 'exactly one' from Stellaris 2.1 on: before that the comparison
	was 'at least' and the built-in tooltip said so (localisation: 1.9/2.0 read 'If at least
	$AMOUNT$ of the following are true', 2.1 onwards 'If $COMPARATOR$ $AMOUNT$ of the
	following statements are true'). An explicit operator can only come from 2.1+, so its
	presence is the one in-file signal that the compact form is safe to write.
	"""
	if depth > 40:
		return False
	for node in nodes:
		if node.get('type') != 'node':
			continue
		val = node.get('val')
		if str(node.get('key', '')) == 'calc_true_if' and isinstance(val, list):
			for child in val:
				if (child.get('type') == 'node' and str(child.get('key', '')) == 'amount'
						and child.get('op') in ('>=', '<=', '<', '>', '!=')):
					return True
		if isinstance(val, list) and _tree_has_modern_calc_true_if(val, depth + 1):
			return True
	return False


def _resolve_xor_form(tree):
	"""How to write an 'exactly one' pattern for this document: 'calc_true_if' or 'or_nand'."""
	if XOR_FORM == 'auto':
		# Mirrors the file's own style, like safe navigation: the compact counted form needs
		# Stellaris 2.1+, so without evidence of that version the OR/NAND pair - which every
		# version understands - is used instead. The default is 'calc_true_if' and is used as is.
		return 'calc_true_if' if _tree_has_modern_calc_true_if(tree) else 'or_nand'
	return XOR_FORM


def _negated_scope_block(node, guard_scopes):
	"""Recognise 'NOT/NOR/NAND = { scope = { ... } }'."""
	if str(node.get('key', '')) not in ('NOT', 'NOR', 'NAND'):
		return None
	children = node.get('val')
	if not isinstance(children, list):
		return None
	inner = None
	for child in children:
		if child.get('type') != 'node' or inner is not None:
			return None
		inner = child
	if inner is None or not isinstance(inner.get('val'), list):
		return None
	scope_name = str(inner.get('key', ''))
	if scope_name not in guard_scopes:
		return None
	return scope_name, inner, inner.get('val', [])


def _nor_scope_block_with_leaves(node, guard_scopes):
	"""Recognise 'NOR = { scope = { C }, leaf1, leaf2, ... }' - a scope block sitting next
	to plain leaves. The scope block can be folded into 'scope? = { ... }' once the leaves
	are lifted out, so return the scope block and its sibling leaves."""
	if str(node.get('key', '')) != 'NOR' or not isinstance(node.get('val'), list):
		return None
	node_children = [c for c in node['val'] if c.get('type') == 'node']
	scope_children = [c for c in node_children
		if isinstance(c.get('val'), list) and str(c.get('key', '')) in guard_scopes]
	if len(scope_children) != 1:
		return None
	scope = scope_children[0]
	others = [c for c in node_children if c is not scope]
	if not others:
		return None
	return str(scope.get('key', '')), scope, scope.get('val', []), others


def _uses_scope_as_value(nodes, scope_name):
	"""True when a node dereferences the scope, e.g. 'is_owned_by = from'.

	Used to keep an existence guard in front of a scope block: the guard may only be
	dropped when the siblings between guard and block cannot touch that scope.
	"""
	if not scope_name:
		return False
	pattern = re.compile(r'(?<![\w@:])' + re.escape(str(scope_name)) + r'(?![\w])')
	for node in nodes:
		if node.get('type') != 'node':
			continue
		if pattern.search(str(node.get('key', ''))):
			return True
		val = node.get('val')
		if isinstance(val, list):
			if _uses_scope_as_value(val, scope_name):
				return True
		elif pattern.search(str(val)):
			return True
	return False


_MACRO_RE = re.compile(r'\$[^$]*\$')


def _strip_macros(text):
	"""Drop '$MACRO$' placeholders from a key - they stand in for literal text."""
	return _MACRO_RE.sub('', str(text))


def _is_known_scope(key):
	"""True for scope links Stellaris defines (see SCOPES), e.g. 'from' or 'space_owner'.

	A dotted path counts when every link in it is known ('root.owner', 'from.owner.owner'),
	and macros are stripped first ('event_target:voidworm_system_$SIZE$' is an event_target).
	Without the dotted case a body like 'root.owner = { is_wilderness_empire = yes }' proved
	nothing at all, which is what let the safe-navigation fold guess at it (00_rules.txt).
	"""
	name = str(key)
	if name.endswith('?'):
		name = name[:-1]
	# Script macros stand in for literal text, so 'event_target:voidworm_system_$SIZE$' is
	# still an event_target scope.
	name = _strip_macros(name)
	if not name:
		return False
	return all(SCOPES_RE.match(part.lower()) is not None for part in name.split('.'))


def _scope_is_guaranteed(scope, guaranteed_scopes=None):
	"""True when the scope is known to be there where we are looking.

	'guaranteed_scopes' holds what a surrounding conjunctive list already asserts
	('exists = scope', 'scope? = { ... }'), ALWAYS_PRESENT_SCOPES the scopes that can
	never be missing at all.
	"""
	name = str(scope)
	if name.endswith('?'):
		name = name[:-1]
	low = name.lower()
	if low in ALWAYS_PRESENT_SCOPES:
		return True
	return any(str(known).lower() == low for known in (guaranteed_scopes or ()))


def _is_unguarded_scope_block(key, node, guaranteed_scopes=None):
	"""True for 'scope = { ... }' where that scope may be missing.

	A negation must not be pushed into such a block: 'not (X exists and A)' is not the
	same as 'X exists and not A' when X can be absent ('not (exists X)' is true then,
	while the pushed form can never be true). The block has to keep carrying the
	existence check itself - as 'X? = { ... }', or by staying inside the NOT.
	"""
	return (isinstance(node.get('val'), list)
		and _is_known_scope(key)
		and not _scope_is_guaranteed(key, guaranteed_scopes))


def _collect_scope_guards(node_list):
	"""Scopes a conjunctive list guarantees for its children."""
	guards = set()
	for node in node_list:
		if node.get('type') != 'node':
			continue
		key = str(node.get('key', ''))
		if key == 'exists' and node.get('op') == '=' and node.get('val'):
			guards.add(str(node.get('val')))
		elif _is_safe_nav_key(key) and key[:-1]:
			# 'X? = { ... }' asserts that X exists, exactly like 'exists = X'.
			guards.add(key[:-1])
		elif key == 'has_owner' and str(node.get('val', '')).lower() == 'yes':
			guards.update(HAS_OWNER_SCOPE_GUARDS)
	return guards


def _or_negation_scope_fold(node):
	"""Recognise 'OR = { NOT = { exists = X }  X = { NOT = { C.. } } }'.

	That OR means 'not(exists X) OR (X exists AND not C..)', which is the same as
	'not(X exists AND C..)' - so the pair collapses into one negated safe navigation
	block, 'NOT = { X? = { C.. } }'.

	The same reading covers the other polarity, which is what 'safeNavigation: revert' writes for
	that block: 'OR = { NOT = { exists = X }  X = { C.. } }' is 'not(exists X) OR (X exists AND C..)'
	= 'not(X exists AND not C..)', so there the folded block holds the negation of C instead -
	'negate' says which way round it is. Returns the parts to rewrite or None.
	"""
	if str(node.get('key', '')) != 'OR' or not isinstance(node.get('val'), list):
		return None
	children = [c for c in node['val'] if c.get('type') == 'node']
	if len(children) != 2:
		return None
	guard_name = None
	guard_node = None
	exists_node = None
	block = None
	for child in children:
		child_key = str(child.get('key', ''))
		if child_key in ('NOT', 'NOR') and isinstance(child.get('val'), list):
			inner = [c for c in child['val'] if c.get('type') == 'node']
			if len(inner) == 1 and str(inner[0].get('key', '')) == 'exists' and inner[0].get('op') == '=' and inner[0].get('val'):
				guard_name = str(inner[0].get('val'))
				guard_node = child
				exists_node = inner[0]
				continue
		if block is not None:
			return None
		block = child
	if not guard_name or block is None:
		return None
	if str(block.get('key', '')).rstrip('?').lower() != guard_name.lower():
		return None
	block_children = [c for c in block.get('val', []) if c.get('type') == 'node']
	if len(block_children) != 1:
		return None
	# One child is what the pair can be restated with: a negation cancels against the 'not' the
	# fold introduces (the 'NOT = { X = { C } }' long form). A positive child has to be negated
	# instead. A 'NOT' wrapper is never worth it - the negation normalisation would push it into
	# the content and change the shape again - so only a flip is taken ('num_ships = 0' ->
	# 'num_ships > 0'). A flip to a negation ('C = yes' -> 'C = no') makes the '?' block read
	# 'NOT = { X? = { C = no } }', a double negation inside the block: the caller in fold mode
	# takes that only while it stays on one line and the OR wrote its guard first
	# ('an4_events.txt'), and the guarded NAND has no such problem - 'NAND = { exists = X
	# X = { C = no } }' is its normal spelling - so the flip is taken there.
	negated = None
	if not _is_negation_node(block_children[0]):
		negated = _negated_node(block_children[0])
		if str(negated.get('key', '')) == 'NOT':
			return None
	return {
		'scope': guard_name,
		'guard': guard_node,
		'exists': exists_node,
		'block': block,
		'inner': block_children[0],
		'negated': negated,
	}


def _negated_safe_nav_block(node, guard_scopes):
	"""Recognise 'NOT = { X? = { ... } }' for a scope the surrounding list guarantees."""
	if str(node.get('key', '')) != 'NOT' or not isinstance(node.get('val'), list):
		return None
	inner = [c for c in node['val'] if c.get('type') == 'node']
	if len(inner) != 1 or not _is_safe_nav_key(inner[0].get('key', '')):
		return None
	scope_name = str(inner[0].get('key', ''))[:-1]
	if scope_name not in guard_scopes or not isinstance(inner[0].get('val'), list):
		return None
	return scope_name, inner[0]


def _take_comment_nodes(nodes):
	"""Turn the comments of blocks that are merged away into full comment lines.

	The merge rebuilds a block from its siblings' contents, so an opener or inline comment of a
	node that disappears ('NOR = { # why ... }') is moved out in front of the merged block rather
	than glued onto another comment line or dropped. The comments are popped off the nodes, so
	nothing renders them twice.
	"""
	out, seen = [], set()
	for node in nodes:
		if not isinstance(node, dict):
			continue
		for meta in ('_cm_open', '_cm_inline', '_cm_close'):
			text = node.pop(meta, None)
			if not text:
				continue
			text = str(text).strip()
			if text and text not in seen:
				seen.add(text)
				out.append({'type': 'comment', 'val': text})
	return out


def _carries_comment(nodes, comment_text):
	"""True when one of the nodes already holds that comment.

	'_get_positive_form()' can return the node itself (or a copy of it, for a scope block
	whose negation was unwrapped), and that copy already carries the comment - adding it
	again would print it twice.
	"""
	wanted = str(comment_text or '').strip()
	if not wanted:
		return True
	for node in nodes:
		if node.get('type') != 'node':
			continue
		for meta in ('_cm_open', '_cm_inline', '_cm_close'):
			if wanted in str(node.get(meta, '')):
				return True
	return False


def _has_following_else(node_list, idx):
	"""True when the conditional at 'idx' is followed by an 'else'/'else_if'."""
	for nxt in node_list[idx + 1:]:
		if nxt.get('type') == 'comment':
			continue
		return str(nxt.get('key', '')) in ('else', 'else_if')
	return False


def _is_last_script(node_list, node):
	"""True when 'node' is the last non-comment entry of its list - its own chain links aside.

	The links of the node's chain ('else_if'/'else' behind an 'if'/'else_if') are not script that
	follows it: a 'break' in the branch they hang off stops the block in front of them, so the
	branch really is the last thing that runs. Counting them was what kept a 'break' inside
	'if = { limit = A ... break }' from ever being folded once the sibling behind it became an
	'else_if' of the same chain - the dispatch-chain fold rewrites that sibling first, in the same
	call, and from then on the branch was no longer "last" ('pirate_events.txt', pirate.5).
	"""
	index = None
	for i, child in enumerate(node_list):
		if child is node:
			index = i
			break
	if index is None:
		return False
	in_chain = (str(node.get('key', '')) in ('if', 'else_if', 'else')
		and node.get('op') == '=')
	for child in node_list[index + 1:]:
		if child.get('type') == 'comment':
			continue
		if (in_chain and child.get('type') == 'node' and child.get('op') == '='
				and str(child.get('key', '')) in ('else_if', 'else')):
			continue
		return False
	return True


def _holds_script(nodes):
	"""True when the list holds anything but comments - a node or a raw block ('switch')."""
	return any(c.get('type') != 'comment' for c in nodes)


def _has_raw_block(nodes):
	"""True when the list holds a raw block ('switch', 'inverted_switch'), comments or not.

	Raw blocks are not 'node's, so a check that only looks at nodes walks straight past them -
	and a rewrite that drops or re-homes the nodes around one changes when it runs.
	"""
	return any(c.get('type') not in ('node', 'comment') for c in nodes)


def _ends_with_break_yes(cond_node):
	"""True when the conditional's last non-comment child is 'break = yes'.

	Comments are skipped, but a raw block ('switch') is content: a 'break' written in front of
	one stops the block before it, so it must not be read as a trailing break.
	"""
	children = cond_node.get('val')
	if not isinstance(children, list):
		return False
	content = [c for c in children if c.get('type') != 'comment']
	if not content:
		return False
	last = content[-1]
	val = last.get('val')
	return (last.get('type') == 'node' and str(last.get('key', '')) == 'break'
		and last.get('op') == '=' and not isinstance(val, list) and str(val).lower() == 'yes')


def _remove_trailing_break(cond_node):
	"""Drop the trailing 'break = yes' node, keeping whatever comment it carried.

	The line the 'break' sat on survives as a comment: it moves onto the script in front of
	it ('delete_ship = this # ...'), or onto the opening brace when the 'break' was the only
	thing in the body.
	"""
	children = cond_node.get('val')
	if not isinstance(children, list):
		return
	nodes = [c for c in children if c.get('type') == 'node']
	if not nodes:
		return
	last = nodes[-1]
	carried = ''.join(last.get(meta, '') for meta in ('_cm_inline', '_cm_close'))
	prev = None
	for child in children:
		if child is last:
			break
		if child.get('type') == 'node':
			prev = child
	kept = []
	for child in children:
		if child is last:
			continue
		kept.append(child)
		if child is prev and carried:
			if isinstance(prev.get('val'), list):
				# a block loses a trailing comment once it is inlined, so the line the
				# 'break' sat on becomes a comment of its own right behind it
				kept.append({'type': 'comment', 'val': carried.strip()})
			else:
				prev['_cm_inline'] = prev.get('_cm_inline', '') + carried
	if carried and prev is None:
		# the 'break' was the only thing in the body: the comment goes on the brace
		cond_node['_cm_open'] = cond_node.get('_cm_open', '') + carried
	cond_node['val'] = kept


def _mentions_event_target_exists(nodes, depth=0):
	"""True when a limit uses 'exists = event_target:...' anywhere in it."""
	if depth > 8:
		return False
	for node in nodes:
		if node.get('type') != 'node':
			continue
		if str(node.get('key', '')) == 'exists' and str(node.get('val', '')).startswith('event_target:'):
			return True
		val = node.get('val')
		if isinstance(val, list) and _mentions_event_target_exists(val, depth + 1):
			return True
	return False


# --- a conditional that tests a name the next one requires --------------------------------------
# 'if = { limit = { NOT = { exists = event_target:X } C } .. save_event_target_as = X }' followed by
# 'if = { limit = { exists = event_target:X } .. }' is the 'create it if it is missing' idiom
# (marauder_events.txt, marauder.560): the first body creates the name the second limit needs, so the
# two are not interchangeable branches and the pair has to keep its order. Both rules that restructure
# such a pair - the if/if reorder and the if/if -> if/else fold - pair a limit with one that negates a
# conjunct of it, so a name the second limit requires is always one the first forbids; comparing those
# two sets is enough, and is also all that can be seen here: the creation is regularly one scope down
# ('space_owner = { save_event_target_as = X }') or several scripted effects away
# (shroud_shadows_scripted_effects.txt sets 'exile_world' three calls deep).
TARGET_PREFIX = 'event_target:'


def _name_test_of(node):
	"""The name a node tests, or None: an event target, a variable or a flag.

	The bare name, so the same thing compares equal however a limit spells it: 'exists =
	event_target:X', 'event_target:X = { .. }' and 'event_target:X? = { .. }' answer 'X';
	'is_variable_set = X' and 'check_variable = { which = X .. }' answer 'X'; 'has_*_flag = X'
	answers 'X'. A plain scope ('overlord', 'root') is not a name anything can create.
	"""
	key = str(node.get('key', '')).lower()
	val = node.get('val')
	if isinstance(val, list):
		base = key[:-1] if key.endswith('?') else key
		if base == 'check_variable':
			for child in val:
				if child.get('type') == 'node' and str(child.get('key', '')) == 'which':
					scalar = child.get('val')
					return _scalar_key(scalar) if isinstance(scalar, str) and scalar else None
			return None
		if base.startswith(TARGET_PREFIX) and len(base) > len(TARGET_PREFIX):
			return base[len(TARGET_PREFIX):]
		return None
	if not isinstance(val, str):
		return None
	value = _scalar_key(val).lower()
	if key == 'exists' and value.startswith(TARGET_PREFIX):
		return value[len(TARGET_PREFIX):]
	if key == 'is_variable_set' and value:
		return value
	if key.startswith('has_') and key.endswith('_flag') and value:
		return value
	return None


def _names_tested(nodes, forbidden=None, required=None, negated=False, depth=0):
	"""(forbidden, required) names of a trigger list.

	'NOT' and 'NOR' flip the side their children land on, 'AND' and the scope blocks keep it, and
	inside 'OR'/'NAND' a child says nothing on its own ('negated' stays None there).
	"""
	if forbidden is None:
		forbidden, required = set(), set()
	if depth > 6:
		return forbidden, required
	for node in nodes or []:
		if node.get('type') != 'node':
			continue
		key = str(node.get('key', ''))
		val = node.get('val')
		is_block = isinstance(val, list)
		if is_block and key in ('NOT', 'NOR'):
			_names_tested(val, forbidden, required, (not negated) if negated is not None else None, depth + 1)
			continue
		if is_block and key in ('OR', 'NAND'):
			_names_tested(val, forbidden, required, None, depth + 1)
			continue
		name = _name_test_of(node)
		if name is not None and negated is not None:
			(forbidden if negated else required).add(name)
		if is_block:
			_names_tested(val, forbidden, required, negated, depth + 1)
	return forbidden, required


def _setup_block_guard(first, second):
	"""True when the first conditional forbids a name the second one requires."""
	forbidden, _ = _names_tested(first['limit'])
	_, required = _names_tested(second['limit'])
	return bool(forbidden & required)


def _dead_nor_scope_block(node):
	"""The '(exists = X, X = { C.. })' pairs a broken NOR leftover was built from, or None.

	While X exists the guard child is true, so the NOR is false no matter what else is in it;
	while X is missing the block cannot be true either. The pattern is what an older, broken
	conversion produced from a guarded, negated block ('X exists' AND X does not match C..), so
	it is repaired into that form - see the caller. A guard is only recognised together with the
	block naming the same scope; a NOR that guards plain conditions ('NOR = { exists = x
	has_planet_flag = y }') is valid script and is left alone.

	Every such pair in the NOR is folded ('paragon_effects.txt': 'exists = leader', 'exists =
	colony' and a 'leader = { .. }' are all in one leftover), and every other child stays where
	it is: the NOR reads 'X does not exist' and drops all of them whatever the intent was, so
	restoring them as the conjunction the tool meant to write - 'not (all of it)' - is the only
	reading that keeps them.

	Returns a list of (scope name, block, guard) or None.
	"""
	if str(node.get('key', '')) != 'NOR' or not isinstance(node.get('val'), list):
		return None
	children = [c for c in node['val'] if c.get('type') == 'node']
	guards = [c for c in children
		if str(c.get('key', '')) == 'exists' and c.get('op') == '='
		and c.get('val') and not isinstance(c.get('val'), list)]
	pairs = []
	used = set()
	for guard in guards:
		guard_name = str(guard['val'])
		if not _is_known_scope(guard_name):
			continue
		blocks = [c for c in children
			if id(c) not in used and isinstance(c.get('val'), list)
			and not _is_safe_nav_key(c.get('key', ''))
			and str(c.get('key', '')).lower() == guard_name.lower()]
		if len(blocks) != 1:
			continue
		block = blocks[0]
		if not [c for c in block['val'] if c.get('type') == 'node']:
			continue
		pairs.append((guard_name, block, guard))
		used.add(id(block))
	# No pair means there is nothing to repair: an 'exists' with no block of its own is a
	# condition like any other, and the NOR that holds it is ordinary script.
	return pairs or None


def _contains_exception_key(nodes, depth=0):
	"""True when script in there uses 'custom_tooltip' or 'text' anywhere."""
	if depth > 8:
		return False
	for node in nodes:
		if node.get('type') != 'node':
			continue
		if str(node.get('key', '')).lower() in IF_IMPLICATION_EXCEPTION_KEYS:
			return True
		if isinstance(node.get('val'), list) and _contains_exception_key(node['val'], depth + 1):
			return True
	return False


def _if_implication_node(if_node, guaranteed_scopes=None):
	"""Rewrite a trigger conditional 'if = { limit = L body }' as 'OR = { NOT = { L } body }'.

	In a trigger list such a conditional means 'L implies body', which is exactly
	'not L OR body'. A limit that is already a negation is negated through its positive form
	instead of being wrapped again, so 'if = { limit = { NOR = { ... } } ... }' becomes
	'OR = { <the OR that NOR denies> ... }' and never stacks two negations
	('00_agreement_term_values.txt' line 879). Returns None when it cannot be expressed as an OR
	(comments inside, empty limit or body) so that nothing is dropped or reordered - and when
	the conditional contains a tooltip ('custom_tooltip'/'text'), whose display would move into
	a branch.
	"""
	children = if_node.get('val')
	if not isinstance(children, list):
		return None
	if _contains_exception_key(children):
		return None
	limit_node = None
	body_nodes = []
	for child in children:
		if child.get('type') != 'node':
			return None
		if child.get('key') == 'limit' and isinstance(child.get('val'), list):
			limit_node = child
		else:
			body_nodes.append(child)
	if limit_node is None or not body_nodes:
		return None
	limit_nodes = []
	for child in limit_node.get('val', []):
		if child.get('type') != 'node':
			return None
		limit_nodes.append(child)
	if not limit_nodes:
		return None
	neg_limit = None
	if len(limit_nodes) == 1 and _is_negation_node(limit_nodes[0]):
		# The limit is already a negation ('NOT = { A }', 'NOR = { ... }', a negation pushed into
		# a scope, ...). Negating it again would stack two - 'not(not A)' is just 'A' - so its
		# positive form is used when that is one clean node. The result keeps the OR shape the
		# implication reads best in ('00_agreement_term_values.txt' line 879: a NOR limit and a
		# NOT body, which would otherwise come out as a NAND inside a NAND).
		positive = [c for c in _get_positive_form(limit_nodes[0], guaranteed_scopes)
				if c.get('type') == 'node']
		if len(positive) == 1:
			neg_limit = positive[0]
	if neg_limit is None:
		if len(limit_nodes) == 1:
			neg_limit = {'key': 'NOT', 'op': '=', 'val': [limit_nodes[0]], 'type': 'node'}
		else:
			neg_limit = {'key': 'NAND', 'op': '=', 'val': limit_nodes, 'type': 'node'}
	# Comments that lived on or in the limit move onto the negation it becomes - dropping
	# the limit node would drop them (inline comment after 'limit = {', leading ones, ...).
	for meta in ('_cm_inline', '_cm_open', '_cm_close', '_cm_preceding'):
		if meta in limit_node:
			neg_limit[meta] = limit_node[meta]
	limit_comments = [c for c in limit_node.get('val', []) if c.get('type') == 'comment']
	if limit_comments:
		neg_limit['val'] = limit_comments + list(neg_limit['val'])
	if len(body_nodes) == 1:
		body = body_nodes[0]
	else:
		body = {'key': 'AND', 'op': '=', 'val': body_nodes, 'type': 'node'}
	or_node = {'key': 'OR', 'op': '=', 'val': [neg_limit, body], 'type': 'node'}
	# Comments that sat on the conditional keep their place on the OR.
	for meta in ('_cm_inline', '_cm_open', '_cm_close', '_cm_preceding'):
		if meta in if_node:
			or_node[meta] = if_node[meta]
	return or_node


def _if_conjunction_node(if_node):
	"""Rewrite a trigger conditional 'if = { limit = L body }' as 'AND = { L body }' - its reading in
	a list that ORs its children (`OR_CONTEXT_KEYS`).

	A solo 'if' whose limit is false leaves the list that holds it its own default: in an ANDed list
	that is true ('L implies body', the implication `_if_implication_node` writes as
	'OR = { NOT = { L } body }'), in a list that ORs its children it is false, so the conditional
	reads 'L and body' there - the limit's children are ANDed with the body's and nothing is negated:
	'limit = { NOT = { has_origin = origin_cybernetic_creed } }' stays 'NOT = { has_origin = ... }'
	(`common/policies/00_policies.txt`, ai_full_rights: an OR of three conditions with such a
	conditional as its middle arm - read as an implication the OR would turn into 'has the ORIGIN or
	is not spiritualist', which is the opposite of the two conditions the author wrote).

	Returns None when the conditional cannot be expressed as one AND (comments inside, empty limit or
	body, a tooltip inside) - the same cases `_if_implication_node` refuses, so an `if` that stays
	written stays written in both contexts.
	"""
	children = if_node.get('val')
	if not isinstance(children, list):
		return None
	if _contains_exception_key(children):
		return None
	limit_node = None
	body_nodes = []
	for child in children:
		if child.get('type') != 'node':
			return None
		if child.get('key') == 'limit' and isinstance(child.get('val'), list) and limit_node is None:
			limit_node = child
		else:
			body_nodes.append(child)
	if limit_node is None or not body_nodes:
		return None
	limit_nodes = []
	for child in limit_node.get('val', []):
		if child.get('type') != 'node':
			return None
		limit_nodes.append(child)
	if not limit_nodes:
		return None
	and_children = list(limit_nodes) + list(body_nodes)
	# The limit block's own comments travel to the first child it becomes.
	first = and_children[0]
	for meta in ('_cm_inline', '_cm_open', '_cm_close', '_cm_preceding'):
		if meta in limit_node:
			first[meta] = limit_node[meta] + first.get(meta, '')
	and_node = {'key': 'AND', 'op': '=', 'val': and_children, 'type': 'node'}
	# Comments that sat on the conditional keep their place on the AND.
	for meta in ('_cm_inline', '_cm_open', '_cm_close', '_cm_preceding'):
		if meta in if_node:
			and_node[meta] = if_node[meta]
	return and_node


def _negation_form(node):
	"""The node as a negation: its positive form when that can be written, else 'NOT = { node }'.

	Returns (node, written) - 'written' is True when no 'NOT = { .. }' wrapper was needed, which is
	what makes a limit cheap to read ('NOT = { X }' unwraps to X, 'a = no' flips to 'a = yes').
	"""
	if _can_be_negation(node):
		positive = [c for c in _get_positive_form(node) if c.get('type') == 'node']
		if len(positive) == 1:
			return positive[0], True
	return {'key': 'NOT', 'op': '=', 'val': [node], 'type': 'node'}, False


def _revert_disjunction_to_if(node_list, parent_key):
	"""A two-child 'OR'/'NAND' that is a direct child of a 'custom_tooltip' is written back as the
	trigger 'if' it means.

	'OR = { A  B }' is 'if = { limit = { NOT = { A } }  B }' and 'NAND = { A  B }' is
	'if = { limit = { A }  NOT = { B } }' - in a list that ANDs its children, which is what a
	'custom_tooltip' holds, a trigger conditional is the implication ('L implies body'), the same
	reading the fold writes as an OR outside a tooltip. The limit is the child whose negation is
	the cheapest to write: 'OR = { A  NOT = { B } }' becomes 'if = { limit = { B }  A }' with no
	NOT at all, while a child that cannot be negated takes the NOT wrapper around it.

	The caller only runs it when the dev option 'CONVERT_TOOLTIP_DISJUNCTION_TO_IF' is on (off by
	default) and only for that one list ('in_tooltip_wrapper'): a trigger nested deeper inside the
	tooltip is ordinary trigger script. Only a list that ANDs its children qualifies as well -
	inside an 'OR'/'NOR'/'NOT' the same conditional reads 'limit AND body' ('_if_conjunction_node')
	- and a comment on the block or inside it keeps it as it is, since the rewrite would move it.
	Returns True when something moved.
	"""
	if parent_key in OR_CONTEXT_KEYS or parent_key == 'calc_true_if':
		return False
	changed = False
	for idx, node in enumerate(node_list):
		if node.get('type') != 'node' or str(node.get('key')) not in ('OR', 'NAND'):
			continue
		if not isinstance(node.get('val'), list):
			continue
		children = [c for c in node['val'] if c.get('type') == 'node']
		if len(children) != 2 or any(c.get('type') == 'comment' for c in node['val']):
			continue
		if any(node.get(meta) for meta in ('_cm_open', '_cm_inline', '_cm_close')):
			continue
		# The two disjuncts: the children themselves for an OR, their negations for a NAND.
		if str(node.get('key')) == 'NAND':
			disjuncts = [_negation_form(child)[0] for child in children]
		else:
			disjuncts = list(children)
		# The limit is the negation of one of them - take the cheapest one to write, the other
		# stays the body.
		candidates = []
		for pick in (0, 1):
			limit_node, written = _negation_form(disjuncts[pick])
			candidates.append((0 if written else 1, pick, limit_node, disjuncts[1 - pick]))
		candidates.sort(key=lambda candidate: (candidate[0], candidate[1]))
		_cost, _pick, limit_node, body_node = candidates[0]
		if_node = {'key': 'if', 'op': '=', 'val': [
			{'key': 'limit', 'op': '=', 'val': [limit_node], 'type': 'node'},
			body_node,
		], 'type': 'node'}
		for meta in ('_cm_inline', '_cm_open', '_cm_close', '_cm_preceding'):
			if meta in node:
				if_node[meta] = node[meta]
		node_list[idx] = if_node
		changed = True
		print("Rewrote a tooltip %s into the if it means" % str(node.get('key')), file=sys.stderr)
	return changed


def _trigger_if_else_or(if_node, else_node, guaranteed_scopes=None):
	"""A trigger 'if = { limit = L  B } else = { C }' as 'OR = { AND = { L B } AND = { not L C } }'.

	In a trigger list the pair picks a branch: 'L and B, or not L and C' - the same expression the
	complementary-OR fold writes in the other direction, so the existing rules carry on from there
	('story_events.txt' story.2, where an if/else an earlier build wrote folds to
	'NOR = { G  AND = { S X } }'). This is the inverse of that fold, which is why it is only
	worth building when the two branches share a condition: the hoist then factors it out and the
	resolution rules reduce the rest. Without one the OR would be folded straight back into the
	same if/else. A tooltip is refused as well - its display would move into a branch.
	"""
	if_children = if_node.get('val')
	else_children = else_node.get('val')
	if not isinstance(if_children, list) or not isinstance(else_children, list):
		return None
	if _contains_exception_key(if_children) or _contains_exception_key(else_children):
		return None
	limit_nodes, body_nodes = [], []
	for child in if_children:
		if child.get('type') == 'comment':
			body_nodes.append(child) # a comment line keeps its place in the branch
			continue
		if child.get('key') == 'limit' and isinstance(child.get('val'), list):
			if limit_nodes:
				return None
			for item in child['val']:
				if item.get('type') != 'node':
					return None
				limit_nodes.append(item)
			continue
		body_nodes.append(child)
	if not limit_nodes or not any(c.get('type') == 'node' for c in body_nodes):
		return None
	if not any(c.get('type') == 'node' for c in else_children):
		return None
	# 'not L', through the positive form when L already is a negation - never two stacked.
	neg_limit = None
	if len(limit_nodes) == 1 and _is_negation_node(limit_nodes[0]):
		positive = [c for c in _get_positive_form(limit_nodes[0], guaranteed_scopes) if c.get('type') == 'node']
		if len(positive) == 1:
			neg_limit = positive[0]
	if neg_limit is None:
		neg_limit = {'key': 'NOT' if len(limit_nodes) == 1 else 'NAND', 'op': '=',
			'val': list(limit_nodes), 'type': 'node'}
	first_arm = {'key': 'AND', 'op': '=', 'type': 'node', 'val': limit_nodes + list(body_nodes)}
	second_arm = {'key': 'AND', 'op': '=', 'type': 'node', 'val': [neg_limit] + list(else_children)}
	# Whatever comment sat on either conditional stays on the arm it becomes.
	_attach_comments(first_arm, if_node)
	_attach_comments(second_arm, else_node)
	if not _extract_common_and_children([first_arm, second_arm])[0]:
		return None
	return {'key': 'OR', 'op': '=', 'type': 'node', 'val': [first_arm, second_arm]}


def _looks_like_trigger_node(node, depth=0):
	"""Positive evidence that a node can only be trigger script.

	A comparison operator is trigger-only, and so are the trigger naming conventions
	('is_ai', 'has_owner', 'num_pops', 'count_owned_planets', 'any_owned_planet', 'exists').
	Anything else - effect verbs like 'set_'/'add_', unknown custom names - is not accepted,
	so the guess never turns an effect conditional into an OR.
	"""
	if node.get('type') != 'node' or depth > 6:
		return False
	key = str(node.get('key', ''))
	low = key.lower()
	if node.get('op') in TRIGGER_COMPARISON_OPS:
		return True
	val = node.get('val')
	if not isinstance(val, list):
		return low in TRIGGER_ONLY_KEYWORDS or low.startswith(TRIGGER_KEY_PREFIXES)
	children = [c for c in val if c.get('type') == 'node']
	if not children:
		return False
	if (key in TRIGGER_CONTEXT_SCOPES or low.endswith('trigger')
			or low.startswith(TRIGGER_QUANTIFIER) or _is_known_scope(key)):
		# Logic, trigger containers, quantifiers and scopes: the children have to be trigger script as well.
		return all(_looks_like_trigger_node(child, depth + 1) for child in children)
	return False


def _body_scan_hint(nodes, depth=0):
	"""'trigger', 'effect' or None for a body - conservative (trigger evidence, no effect evidence).

	The body is scanned in order; a node that proves nothing is skipped, so the conditional
	is left as written when nothing in it is trigger-only.
	"""
	saw_trigger = False
	for node in nodes:
		hint = _body_node_hint(node, depth)
		if hint == 'effect':
			return 'effect'
		if hint == 'trigger':
			saw_trigger = True
	return 'trigger' if saw_trigger else None


def _body_node_hint(node, depth=0):
	"""What one conditional-body node proves: 'trigger', 'effect' or None.

	Positive evidence only: a negation can never appear in an effect body, a trigger leaf
	('is_*', 'has_*', comparisons, 'exists', ...) proves trigger, an effect verb proves
	effect. A scope, trigger or effect block is judged by its contents; anything else
	proves nothing.
	"""
	# TODO: 'switch'/'inverted_switch' parse as 'raw_block', so the guard below returns None
	# before their key is ever checked - a body holding a 'switch' never counts as effect
	# evidence here. If a raw 'switch' should stop the trigger guess, recognise its key before
	# this early return (or in the callers that scan a body).

	if node.get('type') != 'node' or depth > 6:
		return None
	key = str(node.get('key', ''))
	key_low = key.lower()
	op = node.get('op')
	val = node.get('val')
	# Cheap negation test (an effect body never holds one): NOT/NOR/NAND, '!=', '= no',
	# 'count = 0'. A nested 'scope = { leaf = no }' is caught by the recursion below.
	if op == '!=' or (op == '=' and val == 'no') or (key == 'count' and op == '=' and val == '0') \
		or (isinstance(val, list) and key in NEGATION_LOGIC_KEYS):
		return 'trigger'
	if op in TRIGGER_COMPARISON_OPS:
		return 'trigger'
	if not isinstance(val, list):
		if key_low in TRIGGER_ONLY_KEYWORDS or key_low.startswith(TRIGGER_KEY_PREFIXES):
			return 'trigger'
		if key_low.startswith(EFFECT_KEY_PREFIXES) or key_low.endswith('event') or key_low in EFFECT_KEY_KEYWORDS:
			return 'effect'
		return None
	children = [c for c in val if c.get('type') == 'node']
	if key in ('if', 'else_if', 'else'):
		# A conditional is transparent here: its 'limit' is trigger script by definition, and
		# its body is whatever it is, so only the body is scanned. Without this a body of the
		# shape 'X = { if = { limit = { has_star_flag = y } prev = { create_point_of_interest =
		# { ... } } } }' proved nothing at all.
		return _body_scan_hint([c for c in children if c.get('key') != 'limit'], depth + 1)
	# if key in ('if', 'else_if', 'else'): return 'effect' # is the effect conditional chain, never trigger evidence.
	if key in TRIGGER_CONTEXT_SCOPES or key_low.endswith('trigger') or key_low.startswith(TRIGGER_QUANTIFIER):
		return _body_scan_hint(children, depth + 1)
	if _is_known_scope(key):
		return _body_scan_hint(children, depth + 1)
	if (key_low in EFFECT_CONTEXT_SCOPES or key_low.endswith('effect') or key_low.startswith('on_')
		or key_low.startswith(EFFECT_QUANTIFIER) or key_low.startswith(EFFECT_KEY_PREFIXES)):
		# An effect container ('every_*', 'random_*', 'immediate', ...) is effect script no
		# matter what its inner 'limit' holds - do not look inside it.
		return 'effect'
	return None


def _if_condition_guesses_trigger(if_node):
	"""True when 'if = { limit = L body }' can only be trigger script.

	Used for containers we know nothing about. The body is scanned node by node: a
	negation or a trigger leaf / scope block of such proves the conditional is the trigger
	implication ('L implies body'), which can be rewritten as an OR. An effect verb proves
	effect script and stops the scan; a node that proves nothing is skipped. If nothing in
	the body is trigger-only the conditional is left exactly as written.
	"""
	children = if_node.get('val')
	if not isinstance(children, list):
		return False
	if any(c.get('type') != 'node' for c in children):
		return False
	body = [c for c in children if c.get('key') != 'limit']
	if not body:
		return False
	return _body_scan_hint(body) == 'trigger'


def _conditional_limit_and_body(cond_node):
	"""Split an 'if'/'else_if' into its limit and body, or None when not a plain conditional.

	Returns {'limit': [node, ...], 'limit_node': node, 'body': [node, ...]} where 'limit' are
	the node children of the 'limit' block (comments ignored) and 'body' every other child in
	order (comments included, so they survive a rewrite into 'else').
	"""
	children = cond_node.get('val')
	if not isinstance(children, list):
		return None
	limit_node = None
	body_nodes = []
	for child in children:
		if child.get('type') == 'comment':
			body_nodes.append(child)
			continue
		if child.get('key') == 'limit' and isinstance(child.get('val'), list) and limit_node is None:
			limit_node = child
		else:
			body_nodes.append(child)
	if limit_node is None:
		return None
	limit_nodes = [c for c in limit_node.get('val', []) if c.get('type') == 'node']
	return {'limit': limit_nodes, 'limit_node': limit_node, 'body': body_nodes}

def _looks_like_script(text):
	"""True when a comment reads as commented-out script rather than prose.

	The text is what follows the '#'; a line that carries an operator, a brace or a macro
	bracket is a piece of script its author disabled ('# custom_tooltip = distar.2030.a.tooltip.
	mat', '# [[GENDER]'), and it is kept even in the one conversion that drops a comment. Prose
	('Do nothing, the leader already matches') has none of them.
	"""
	return any(char in str(text) for char in '={}[]')

def _empty_body_if_else(node_list, idx):
	"""Recognise 'if = { limit = L }' followed by 'else = { B }' (an empty if-body).

	An empty body is true, so 'if L then true else B' is 'L OR B' - in trigger script. In an
	effect that pair runs B when L is false, which is the same 'if' with its limit negated
	('L OR B' would not even be valid effect script); the caller picks the spelling.

	Returns the OR node it would take, the index of the 'else', the nodes whose leaves decide
	trigger/effect and the pieces the effect-side fold needs - or None when the shape is
	anything else (an if with a body, no 'else', or a comment sitting on the blocks
	themselves, which dropping the block would lose).
	"""
	children = node_list[idx].get('val')
	if not isinstance(children, list):
		return None
	limit_node = None
	for child in children:
		if child.get('type') == 'comment':
			continue
		if child.get('key') == 'limit' and isinstance(child.get('val'), list) and limit_node is None:
			limit_node = child
		else:
			return None
	if limit_node is None:
		return None
	j = idx + 1
	while j < len(node_list) and node_list[j].get('type') == 'comment':
		j += 1
	if j >= len(node_list):
		return None
	else_node = node_list[j]
	if str(else_node.get('key', '')) != 'else' or not isinstance(else_node.get('val'), list):
		return None
	if any(m in limit_node or m in else_node for m in ('_cm_open', '_cm_inline', '_cm_close')):
		return None
	limit_children = list(limit_node.get('val', []))
	# A dead-NOR leftover in the limit has to be put right before it is negated below: taking
	# the NOR's own positive form turns the whole condition into an OR, which is the one reading
	# that loses every child ('paragon_effects.txt', 'set_starting_governor_effect', where the
	# leftover sat in the limit of an if/else with an empty body).
	_repair_dead_nor_scopes(limit_children)
	else_children = list(else_node.get('val', []))
	between = [n for n in node_list[idx + 1:j] if n.get('type') == 'comment']

	def as_conjunction(side):
		"""The side as one node: a bare child, or an AND block when it is a conjunction.

		The limit and the else body are each ANDed, so a side with several children keeps
		its own AND block instead of being split into OR siblings.
		"""
		nodes = [c for c in side if c.get('type') == 'node']
		if len(nodes) == 1 and len(nodes) == len(side):
			return nodes[0]
		return {'key': 'AND', 'op': '=', 'val': side, 'type': 'node'}

	or_children = [as_conjunction(limit_children)]
	or_children += between
	or_children.append(as_conjunction(else_children))
	or_node = {'key': 'OR', 'op': '=', 'val': or_children, 'type': 'node'}
	trigger_nodes = [c for c in limit_children + else_children if c.get('type') == 'node']
	# The pieces the effect-side fold needs: it keeps the conditional and negates its limit
	# instead of turning the pair into an OR. A comment inside the body is reported so the
	# callers can sort it: prose described the body that is going away, a line that reads as
	# disabled script is kept ('_looks_like_script').
	return {'or': or_node, 'else_idx': j, 'trigger_nodes': trigger_nodes,
		'limit_children': limit_children, 'else_children': else_children, 'between': between,
		'body_comments': [c for c in children if c.get('type') == 'comment']}

def _splice_single_item_arms(or_node):
	"""Replace 'AND = { X }' (and 'OR'/'this') arms of an OR with 'X' where X is the only node.

	Factoring a shared leaf out of two AND arms can empty one of them down to 'AND = { NOT S }'.
	The OR then still reads as 'two AND blocks' to '_or_to_if_else', which spells it as an
	if/else that repeats the shared leaf and - in a trigger list, where an 'and' is implied by
	juxtaposition - only says the same thing at five times the length. Spliced, the arm is a
	bare 'NOT = { S }', which is exactly the shape the OR block below reduces to a NAND
	('OR = { NOT S  AND = { S  NOT C } }' -> 'NAND = { S C }').

	Returns True when anything moved; the caller re-examines the node on the next pass.
	"""
	spliced = []
	changed = False
	for child in or_node.get('val', []):
		replacement = _split_single_item_logic(child) if isinstance(child, dict) else None
		if replacement is None:
			spliced.append(child)
		else:
			spliced.extend(replacement)
			changed = True
	if changed:
		or_node['val'] = spliced
	return changed


def _or_to_if_else(or_node):
	"""'OR = { AND = { A ...B }  AND = { not A ...C } }' -> 'if = { limit = { A } ...B } else = { ...C }'.

	Both branches share the same condition, one positive, one negated, so '(A AND B) OR
	(not A AND C)' is 'if A then B else C' - which evaluates A once. Returns None when the
	OR is anything else (not exactly two AND blocks, no complementary condition, or a
	comment the rewrite would drop). A branch that ends up empty takes the 'else' with it -
	'if A then B' alone already says that.
	"""
	children = [c for c in or_node.get('val', []) if c.get('type') == 'node']
	if len(children) != 2:
		return None
	and1, and2 = children
	# A branch the NOR merging re-spelled ('NOR = { not-a b }' for 'AND = { a NOT = { b } }') is
	# read as the conjunction it is, so a file that was formatted once still folds on the next
	# run ('infernals_1_events.txt' infernals.25).
	shallow1, shallow2 = _conjunctive_view(and1), _conjunctive_view(and2)
	if shallow1 is None or shallow2 is None:
		return None
	# The pair can also hide behind a NOR one level down: one branch says 'is_colony = no', the
	# other holds a NOR with 'is_colony = yes' in it. The pair is looked for in that expanded
	# reading - what lets a file that has been formatted once still fold
	# ('on_action_events_2.txt', action.110) - but the branches are rebuilt from their own children
	# ('_without_conjunct'), so nothing is un-NORed unless the consumed condition sits inside one.
	search1, search2 = shallow1, shallow2
	if _has_nested_nor([shallow1, shallow2]):
		search1 = _conjunctive_view(and1, expand=True) or shallow1
		search2 = _conjunctive_view(and2, expand=True) or shallow2
	# Comment lines between the branches belong to the branch they sit in front of and move onto
	# the 'if'/'else' it becomes; a comment inside a branch body travels with that body. The only
	# comment that needs moving by hand is the one on the condition that gets consumed below.
	branch_leading = {}
	pending = []
	for child in or_node.get('val', []):
		if child.get('type') == 'comment':
			pending.append(child)
			continue
		branch_leading[id(child)] = list(pending)
		pending = []
	# Branches that still share a condition are hoisted apart first (that is what the caller does
	# for a conjunctive list); folding them here would repeat the shared condition in both bodies.
	if _extract_common_and_children([_conjunctive_block(and1, search1),
			_conjunctive_block(and2, search2)])[0]:
		return None
	for pos, neg, pos_view, neg_view, pos_search, neg_search in (
			(and1, and2, shallow1, shallow2, search1, search2),
			(and2, and1, shallow2, shallow1, search2, search1)):
		for a in pos_search:
			if a.get('type') != 'node' or _is_negation_node(a):
				continue
			for na in neg_search:
				if na.get('type') != 'node' or not _is_negation_node(na):
					continue
				if not _limits_are_negations([a], [na]):
					continue
				# Both branches are rebuilt from their own children: the condition that was consumed
				# leaves the list, or the NOR that asserted it.
				body_pos = _without_conjunct(pos_view, a)
				body_neg = _without_conjunct(neg_view, na)
				if body_pos is None or body_neg is None:
					continue
				# 'na' is consumed by the implicit negation of the limit, so its own comments
				# have to move onto the else body - the branch it decides.
				consumed_comments = []
				if isinstance(na.get('val'), list):
					consumed_comments = [c for c in na['val'] if c.get('type') == 'comment']
				if_node = {'key': 'if', 'op': '=', 'val': [{'key': 'limit', 'op': '=', 'val': [a], 'type': 'node'}] + body_pos, 'type': 'node'}
				# A comment on the OR itself describes the whole statement, so it moves onto the 'if'.
				_attach_comments(if_node, or_node)
				else_node = {'key': 'else', 'op': '=', 'val': consumed_comments + body_neg, 'type': 'node'}
				# A comment written on the branch brace ('AND = { # why ...') describes that
				# branch, so it moves onto the 'if'/'else' the branch becomes instead of going
				# missing (00_rules.txt, can_access_decisions).
				_carry_branch_comments(if_node, pos)
				_carry_branch_comments(else_node, neg)
				_carry_branch_comments(else_node, na)
				# Same for the comment lines in front of a branch.
				if branch_leading.get(id(pos)):
					if_node['val'] = branch_leading[id(pos)] + if_node['val']
				if branch_leading.get(id(neg)):
					else_node['val'] = branch_leading[id(neg)] + else_node['val']
				# An 'else' that ends up holding nothing says nothing: '(A and B) or (not A)'
				# is 'A implies B', and the emptied branch is exactly the case the arm
				# splicing produces ('AND = { not A }' loses its own negation). Written out,
				# it is a dead block that also has to be carried through every later pass.
				if not else_node['val']:
					return {'if': if_node}
				return {'if': if_node, 'else': else_node}
	return None


def _next_real_sibling(node_list, idx):
	"""The next node after 'idx' that is not a comment, or None."""
	for j in range(idx + 1, len(node_list)):
		if node_list[j].get('type') == 'comment':
			continue
		return node_list[j]
	return None


def _merge_nested_if(node_list, idx):
	"""'if = { limit = A  if = { limit = B  body } }' -> 'if = { limit = { A B }  body }'.

	Trigger script reads that as 'A implies (B implies body)' and effect script as 'run body when
	A and B both hold' - both are '(A and B) implies body', so the two limits are ANDed into one.
	Only conditionals that stand alone qualify: no 'else'/'else_if' may follow either of them (that
	branch covers 'A is false', which a merged limit can no longer express), and the outer body may
	hold nothing but the inner 'if' - comments aside, and those keep their place.
	"""
	node = node_list[idx]
	if node.get('type') != 'node' or node.get('key') != 'if' or node.get('op') != '=':
		return False
	if not isinstance(node.get('val'), list):
		return False
	following = _next_real_sibling(node_list, idx)
	if following is not None and following.get('key') == 'else_if':
		# An 'else_if' chain is a dispatch pattern with a limit per branch - not a nesting mistake.
		return False

	limits, inner = [], None
	for child in node['val']:
		if child.get('type') == 'comment':
			continue
		if child.get('key') == 'limit' and isinstance(child.get('val'), list):
			limits.append(child)
			continue
		if child.get('key') == 'if' and isinstance(child.get('val'), list) and inner is None:
			inner = child
			continue
		return False # real script next to the inner 'if': the outer body is not empty
	if len(limits) > 1 or inner is None:
		return False
	inner_limits = [c for c in inner['val']
		if c.get('type') == 'node' and c.get('key') == 'limit' and isinstance(c.get('val'), list)]
	if len(inner_limits) != 1:
		return False
	inner_limit = inner_limits[0]
	inner_body = [c for c in inner['val'] if c is not inner_limit]
	# The body has to do something - an empty one would only leave 'if = { limit = ... }' behind -
	# and an 'else'/'else_if' inside it means the inner conditional is not a plain 'B implies body'.
	if not any(c.get('type') == 'node' for c in inner_body):
		return False
	if any(c.get('type') == 'node' and c.get('key') in ('else', 'else_if') for c in inner_body):
		return False
	# An 'else' after the outer conditional makes the merge impossible: it covers "A is false", and
	# a merged limit would make it cover "A holds and B does not" as well. Say so, with everything
	# needed to find the spot - the file and the inner limit as written.
	if following is not None and following.get('key') == 'else':
		hint = "nested 'if' inside an 'if' with an 'else' - limits not merged: " + (
			' '.join(block_to_string([inner_limit]).split()) or '(no limit)')
		if SOURCE_NAME:
			hint = SOURCE_NAME + ': ' + hint
		if hint not in LAST_HINTS:
			LAST_HINTS.append(hint)
		return False

	# The limits: A's children, then B's, with B's own brace comment kept between them.
	limit_node = limits[0] if limits else {'key': 'limit', 'op': '=', 'val': [], 'type': 'node'}
	merged_children = list(limit_node.get('val') or [])
	merged_children.extend(_take_comment_nodes([inner_limit]))
	merged_children.extend(inner_limit.get('val') or [])
	limit_node['val'] = merged_children

	# The body: what the inner conditional carried, in the slot it had in the outer body.
	before, after, seen = [], [], False
	for child in node['val']:
		if child is inner:
			seen = True
			continue
		if child is limit_node or child.get('type') != 'comment':
			continue
		(after if seen else before).append(child)
	node['val'] = [limit_node] + before + _take_comment_nodes([inner]) + inner_body + after
	node.pop('_fp', None)
	print("Merged a nested conditional into the outer one", file=sys.stderr)
	return True


def _negates_all(negatives, positives):
	"""True when each 'negatives' entry is the negation of a different 'positives' one."""
	if len(negatives) != len(positives) or not negatives:
		return False
	taken = [False] * len(positives)

	def _assign(index):
		if index == len(negatives):
			return True
		for pos_index, positive in enumerate(positives):
			if taken[pos_index] or not _limits_are_negations([negatives[index]], [positive]):
				continue
			taken[pos_index] = True
			if _assign(index + 1):
				return True
			taken[pos_index] = False
		return False

	return _assign(0)


def _xor_members(xor_node):
	"""Members of an 'exactly one of {A, B, ...}' pattern written out in full.

	The two-member case is '(A AND not B) OR (not A AND B)'; the K-member case is one 'AND'
	per member, holding that member positive and every other member negated. The enclosing
	node is an 'OR' for the positive form and a 'NOR' (or 'NOT = { OR = ... }') for 'not
	exactly one' - only that node's own children are inspected, so both read the same way.

	Returns the members in written order, or None when the shape is anything else: a repeated
	member, an arm that is not the negation of all the others, more than four members, or a
	comment anywhere inside - the rewrite drops the whole sub-structure, so a comment in it
	would go missing.
	"""
	if any(xor_node.get(meta) for meta in ('_cm_open', '_cm_inline', '_cm_close')):
		return None
	children = xor_node.get('val', [])
	if any(c.get('type') == 'comment' for c in children):
		return None
	if _has_raw_block(children):
		# 'switch' and friends parse as raw blocks: a fold would drop them silently.
		return None
	arms = []
	for arm in children:
		if arm.get('type') != 'node' or arm.get('key') != 'AND' or not isinstance(arm.get('val'), list):
			return None
		if any(arm.get(meta) for meta in ('_cm_open', '_cm_inline', '_cm_close')):
			return None
		if any(c.get('type') == 'comment' for c in arm['val']):
			return None
		if _has_raw_block(arm['val']):
			return None
		arms.append([c for c in arm['val'] if c.get('type') == 'node'])
	# one arm per member, each exactly as wide as there are members
	if not 2 <= len(arms) <= 4 or any(len(arm) != len(arms) for arm in arms):
		return None
	members = []
	for arm in arms:
		positives = [c for c in arm if not _is_negation_node(c)]
		if len(positives) != 1:
			return None
		members.append(positives[0])
	for i in range(len(members)):
		for j in range(i + 1, len(members)):
			if nodes_are_equal(members[i], members[j]):
				return None
	for index, arm in enumerate(arms):
		others = [m for j, m in enumerate(members) if j != index]
		if not _negates_all([c for c in arm if c is not members[index]], others):
			return None
	return members


def _calc_true_if_node(members, negated=False):
	"""'calc_true_if' over 'members': 'amount = 1' (exactly one) or 'amount != 1' (not one)."""
	amount = {'key': 'amount', 'op': '!=' if negated else '=', 'val': '1', 'type': 'node'}
	children = [copy.deepcopy(m) for m in members]
	for child in children:
		child.pop('_fp', None)
	return {'key': 'calc_true_if', 'op': '=', 'val': [amount] + children, 'type': 'node'}


def _or_nand_node(members):
	"""'AND = { OR = { A B } NAND = { A B } }': 'exactly one' without 'calc_true_if'."""
	first, second = (copy.deepcopy(m) for m in members)
	for child in (first, second):
		child.pop('_fp', None)
	any_node = {'key': 'OR', 'op': '=', 'val': [first, second], 'type': 'node'}
	both_node = {'key': 'NAND', 'op': '=', 'val': [copy.deepcopy(first), copy.deepcopy(second)], 'type': 'node'}
	return {'key': 'AND', 'op': '=', 'val': [any_node, both_node], 'type': 'node'}


def _xor_replacements(members, negated):
	"""What an 'exactly one' pattern becomes, or None when this form cannot express it."""
	if _ACTIVE_XOR_FORM == 'calc_true_if':
		return [_calc_true_if_node(members, negated)]
	if negated or len(members) != 2:
		# OR/NAND has no spelling for 'not exactly one' nor for three or more members.
		return None
	return [_or_nand_node(members)]


def _positive_member(node):
	"""The positive form of a condition, or the condition itself when it is already positive.

	'_get_positive_form' is meant for a node that *is* a negation - handed a plain trigger leaf,
	it returns nothing at all - so the polarity is decided here first.
	"""
	if not _is_negation_node(node):
		if any(node.get(meta) for meta in ('_cm_open', '_cm_inline', '_cm_close')):
			return None
		return node
	positive = _get_positive_form(node)
	if len(positive) != 1:
		return None
	only = positive[0]
	if only.get('type') != 'node':
		return None
	if any(only.get(meta) for meta in ('_cm_open', '_cm_inline', '_cm_close')):
		return None
	return only


def _trigger_if_else_xor(node_list, idx):
	"""The same 'exactly one of {A, B}' pattern written as a trigger 'if'/'else' pair.

	In trigger script 'if = { limit = { A } B } else = { C }' means '(A then B) and (not A then
	C)', i.e. '(A and B) or (not A and C)'. Once C is the negation of B the pair is a count over
	the two conditions: with exactly one of 'A'/'B' negated it says 'exactly one of {positive A,
	positive B}', and with both or neither negated it says the opposite, 'both or neither'. That
	is the very expression the OR spelling folds into - the shape an earlier build wrote for it -
	so both spellings come out alike.

	Returns (members, negated), 'negated' True for the 'both or neither' reading, or None when
	the pair is anything else: a comment in a part the rewrite drops, more than one condition on
	either side, an 'else_if' behind the 'else', or a repeated member.
	"""
	if idx + 1 >= len(node_list):
		return None
	if_node = node_list[idx]
	else_node = node_list[idx + 1]
	if (else_node.get('type') != 'node' or else_node.get('key') != 'else'
			or else_node.get('op') != '=' or not isinstance(else_node.get('val'), list)):
		return None
	if _has_following_else(node_list, idx + 1):
		return None
	for carrier in (if_node, else_node):
		if any(carrier.get(meta) for meta in ('_cm_open', '_cm_inline', '_cm_close')):
			return None
	first = _conditional_limit_and_body(if_node)
	if first is None or len(first['limit']) != 1:
		return None
	body_nodes = [c for c in first['body'] if c.get('type') == 'node']
	else_nodes = [c for c in else_node['val'] if c.get('type') == 'node']
	if len(body_nodes) != 1 or len(else_nodes) != 1:
		return None
	for part in (if_node.get('val', []), else_node['val'], first['limit_node'].get('val', [])):
		if any(c.get('type') == 'comment' for c in part):
			return None
	condition = first['limit'][0]
	then_body = body_nodes[0]
	if not _is_negation(then_body, else_nodes[0]):
		return None
	first_member = _positive_member(condition)
	second_member = _positive_member(then_body)
	if first_member is None or second_member is None:
		return None
	if nodes_are_equal(first_member, second_member):
		return None
	# exactly one of the two negated reads as XOR, both or neither as the opposite (XNOR)
	return [first_member, second_member], _is_negation_node(condition) == _is_negation_node(then_body)


def _xor_to_calc_true_if(xor_node, negated=False):
	"""'OR = { AND = { not A B } AND = { A not B } }' -> 'calc_true_if = { amount = 1 A B }'.

	That OR holds when exactly one member is true, and 'calc_true_if' counts the members that
	are true, so 'amount = 1' is the same expression in one node instead of three. A 'NOR'
	over the same arms ('not exactly one') becomes 'amount != 1', which covers a count of
	zero or of two-and-more the same way. Trigger-side, and Stellaris 2.1+ only: before that
	'=' on 'amount' was read as 'at least' (see '_tree_has_modern_calc_true_if').
	"""
	members = _xor_members(xor_node)
	if members is None:
		return None
	return _calc_true_if_node(members, negated)


def _xor_to_or_nand(xor_node, negated=False):
	"""'OR = { AND = { not A B } AND = { A not B } }' -> 'AND = { OR = { A B } NAND = { A B } }'.

	'Exactly one of A and B' is also 'at least one, but not both' - the XOR idiom the wiki
	uses - and every Stellaris version understands OR/NAND, unlike 'amount = 1' on
	'calc_true_if'. Nothing is gained for three or more members ('at most one of three' has no
	OR/NAND spelling) nor for the negated form, so both are left as they are.
	"""
	if negated:
		return None
	members = _xor_members(xor_node)
	if members is None or len(members) != 2:
		return None
	return _or_nand_node(members)


def _nor_children(node):
	"""Children a merge may lift out of 'node', or None when it is not a negation of a list.

	'NOT = { OR = { x y } }' means 'NOR = { x y }', but the fold that says so runs at the end of
	'optimize_node_list'. A merge that met the NOT before that fold could only put the whole OR
	inside the NOR ('NOR = { OR = { x y } }'), which flattened a pass later. Reading the OR's
	children here gives the fold's result in the same pass.

	A comment on the OR, or any comment inside it, keeps the merge out: the NOR this merge
	builds is a new node and would drop them. 'NOR' is returned as written - its own fold has
	already happened.
	"""
	if node.get('type') != 'node' or not isinstance(node.get('val'), list):
		return None
	if node.get('key') == 'NOR':
		return node['val']
	if node.get('key') != 'NOT':
		return None
	inner = [child for child in node['val'] if child.get('type') == 'node']
	if len(inner) != 1 or len(inner) != len(node['val']):
		return None
	or_node = inner[0]
	if or_node.get('key') != 'OR' or not isinstance(or_node.get('val'), list):
		return None
	if any(meta in or_node for meta in ('_cm_open', '_cm_inline', '_cm_close', '_cm_preceding')):
		return None
	if any(child.get('type') == 'comment' for child in or_node['val']):
		return None
	if not any(child.get('type') == 'node' for child in or_node['val']):
		return None
	return or_node['val']

def _fold_not_shapes(node, guaranteed=None):
	"""Spell a 'NOT' block as the shape it means, or False when it is already that shape.

	'NOR = { x y }' is 'NOT = { OR = { x y } }', 'NAND' is the same over an 'AND', and
	'NOT = { NOT = { x y } }' is the plain 'AND' - and the double negation cancels the other way as
	well: 'NOT = { NAND = { x y } }' is 'AND = { x y }' and 'NOT = { NOR = { x y } }' is
	'OR = { x y }'. The inner block is spliced into the outer one,
	which takes its spelling, so every fold removes exactly one wrapper node - calling this until
	it stops changing anything is safe. A 'NOT' holding several conditions is how the script
	writes 'none of them', which is the 'NOR' spelling: the wiki lists NOT as taking one
	statement ("if you use more than one, it will usually work, but can cause unforeseen bugs,
	as well as put an error in the error.log file") and spells the same statement 'NOR = { x y }'
	- "true if none of the conditional statements inside the block evaluate to true". Reading it
	as 'not(all of them)' - the 'NAND' spelling - is the opposite statement and drops conditions
	('paragon_effects.txt' lost 'a leader exists but has another class'). Where the tool negates
	a conjunction itself the answer is unambiguous and it writes 'NAND' explicitly ('_not_node').

	The walk in 'optimize_node_list' meets each node once, and a rule that creates a NOT late in
	that walk (a 'NOR' with a single child becomes one, a scope fold wraps a leaf) is therefore
	only folded on the next pass over the whole file. '_settle_list' calls this again on a list a
	stage has just finished, which is the same fold without the pass.
	"""
	if node.get('type') != 'node' or node.get('key') != 'NOT' or not isinstance(node.get('val'), list):
		return False
	children = [child for child in node['val'] if child.get('type') == 'node']
	if len(children) > 1:
		node['key'] = 'NOR'
		return True
	if len(children) != 1 or not isinstance(children[0].get('val'), list):
		return False
	child = children[0]
	spelling = {'OR': 'NOR', 'AND': 'NAND', 'NOT': 'AND', 'NAND': 'AND', 'NOR': 'OR'}.get(child.get('key'))
	if not spelling:
		return False
	node['key'] = spelling
	node['val'] = [c for c in node['val'] if c.get('type') == 'comment'] + child['val']
	# The inner block is folded in, so its own comments travel along. 'NOT = { NOT = ... }' joins
	# the two opening comments with a space; the 'OR'/'AND' spellings append, as they always did.
	if child.get('key') == 'NOT':
		if node.get('_cm_open') or child.get('_cm_open'):
			node['_cm_open'] = (node.get('_cm_open', '') + ' ' + child.get('_cm_open', '')).strip()
		if '_cm_close' in child: node['_cm_close'] = child['_cm_close']
	else:
		if child.get('_cm_open'):
			node['_cm_open'] = node.get('_cm_open', '') + child['_cm_open']
		if '_cm_close' in child: node['_cm_close'] = child['_cm_close']
		if '_cm_inline' in child: node['_cm_inline'] = child['_cm_inline']
	print({'OR': "Removed double negation NOT-NOR", 'AND': "Removed double negation NOT-NAND",
		'NOT': "Removed double negation NOT-NOT",
		'NOR': "Created NOR from NOT-OR", 'NAND': "Created NAND from NOT-AND"}[child.get('key')], file=sys.stderr)
	return True

def _not_child(node):
	"""A 'NOT = { ... }' child - the second negation a NAND around it cancels.

	'NOT = { any_X = { ... } }' is the shape the count_ -> any_ rewrite leaves behind, 'NOT = { x }'
	the one the script writes for a condition it cannot flip; either way the NOT's positive form
	(the block, or the leaf) takes its place.
	"""
	return str(node.get('key')) == 'NOT' and isinstance(node.get('val'), list)


def _fold_nand_of_negations(node):
	"""Cancel the double negation of a 'NAND' holding a negation.

	'NAND = { NAND = { A B }  X }' reads 'not(not(A and B) and X)', i.e. '(A and B) or not X'. Spelled
	as a NAND the negation sits inside the block that negates it a second time - a double negation the
	reader has to undo, and the shape the trigger implication leaves behind when the negated limit
	turns into a NAND ('if = { limit = L body }' is 'OR = { NOT = { L } body }'): the last vanilla
	report of it was 'NAND = { NAND = { is_robotic = yes  from = { has_policy_flag = robots_outlawed } }
	from = { has_origin = origin_broken_shackles } }'. As the OR each negation cancels once: a child
	that already is a negation contributes its positive form, every other child its 'NOT = { .. }'.

	A 'NOT' child is the same double negation and cancels into the OR as well: with
	'NAND = { NOT = { A }  b }' reading 'not(not A and b)' = 'A or not b'. The NOT's positive form
	takes its place and the other children keep *one* negation between them - a 'NOT = { b }' for one
	child, a nested 'NAND = { b c }' for two or more. That is the shape the count_ -> any_ rewrite
	leaves inside a NAND ('count_X = { count = 0 }' written as 'NOT = { any_X = { } }'), and it is why
	the rewrite writes that NOT wherever it lands.

	Two shapes stay as they are. A wide NAND - more than three children - with a single double
	negation is how an OR of that size with one positive child reads ('OR = { NOT A  NOT B  NOT C  D }'
	is 'NAND = { A  B  C  NOT = { D } }'): there the one NOT is cheaper than three, so it is kept, and
	the OR -> NAND branch of the walk may write it. And 'NAND = { a  b = no }' is how the script writes
	'not both', with no double negation to undo; a scope-wrapped negation keeps the existence check
	that pushing the NOT out would drop.

	The other direction - a NAND being made out of an OR - asks the same question in the OR branch of
	the walk: only an OR whose every child can be written as a negation becomes a NAND, so a NOT is
	never wrapped around a child there to be cancelled here again.
	"""
	if node.get('type') != 'node' or str(node.get('key')) != 'NAND' or not isinstance(node.get('val'), list):
		return False
	children = [child for child in node['val'] if child.get('type') == 'node']
	if len(children) < 2:
		return False
	nested = [child for child in children
		if str(child.get('key')) == 'NAND' and isinstance(child.get('val'), list)]
	if not nested and not any(_not_child(child) for child in children):
		return False
	if len(children) > 3 and sum(1 for child in children
			if str(child.get('key')) in NEGATION_LOGIC_KEYS and isinstance(child.get('val'), list)) == 1:
		return False
	if nested:
		new_children = []
		for item in node['val']:
			if item.get('type') != 'node':
				new_children.append(item)
				continue
			if not _is_negation_node(item):
				new_children.append({'key': 'NOT', 'op': '=', 'val': [item], 'type': 'node'})
				continue
			positive = _get_positive_form(item)
			if not positive:
				return False
			new_children.extend(positive)
	else:
		new_children = []
		rest = []
		for item in node['val']:
			if item.get('type') != 'node':
				rest.append(item)
				continue
			if _not_child(item):
				positive = _get_positive_form(item)
				if not positive:
					return False
				new_children.extend(positive)
			else:
				rest.append(item)
		rest_nodes = [item for item in rest if item.get('type') == 'node']
		if not rest_nodes:
			new_children.extend(rest)
		else:
			new_children.append({'key': 'NOT' if len(rest_nodes) == 1 else 'NAND',
				'op': '=', 'val': rest, 'type': 'node'})
	node['key'] = 'OR'
	node['val'] = new_children
	node.pop('_fp', None)
	print("Resolved a NAND holding a negation into an OR", file=sys.stderr)
	return True


def _can_be_negation(node, guaranteed_scopes=None):
	"""True when a child can be written as a negation without wrapping it in a 'NOT = { .. }'.

	Either it already is one ('a = no', 'NOT = { .. }', 'NOR'/'NAND' = { .. }) or it is a comparison
	the negator flips ('count > 0', 'h < 3'). A scope block, a tooltip or a plain string leaf
	('has_valid_civic = civic_x') cannot: negating it takes a NOT around it.
	"""
	if _is_negation_node(node):
		return True
	if node.get('key') in ('limit', 'trigger'):
		return False
	return bool(_negate_numerical_comparison_recursively(node, dry_run=True, guaranteed_scopes=guaranteed_scopes))


def _combine_negations(node_list, parent_key, guaranteed):
	"""Merge every run of neighbouring negations in this list into one NOR/NAND block.

	'A = no' next to 'NOT = { x }' is one 'NOT = { A x }', a scope block counts as the negation
	of its positive form, and a comment inside the run travels to the child it belongs to. A
	merge can expose another, so one sweep is repeated until the list stops shrinking; each
	merge removes at least one node, so that ends. It used to be a 122-line stage copied into a
	per-node loop - one sweep of the list per node in it, with the repetition hidden in the walk.
	"""
	changed_any = False
	while True:
		if parent_key in NON_NEGATABLE_SCOPES:
			return node_list, changed_any
		new_list = []
		changed = False
		i = 0
		while i < len(node_list):
			node = node_list[i]

			is_candidate_node = _is_negation_node(node)
			if is_candidate_node and node.get('key') == 'NOT':
				child_val = node.get('val')
				if (isinstance(child_val, list) and len(child_val) == 1 and child_val[0].get('key') in ('OR', 'AND')):
					is_candidate_node = False

			if not is_candidate_node:
				new_list.append(node)
				i += 1
				continue

			if _has_text(node):
				new_list.append(node)
				i += 1
				continue

			# User preference: Avoid Boolean yes conversion in merges (becomes double negation 'no' inside NOR).
			# But allow 'no' conversion (becomes 'yes' inside NOR).
			if node.get('val') == 'yes':
				new_list.append(node)
				i += 1
				continue

			# Found a potential start of a mergeable sequence. Look ahead for more.
			sequence = [node]
			j = i + 1
			while j < len(node_list):
				next_node = node_list[j]
				is_comment = next_node['type'] == 'comment'

				is_candidate_next_node = _is_negation_node(next_node)
				if is_candidate_next_node and next_node.get('key') == 'NOT':
					child_val = next_node.get('val')
					if (isinstance(child_val, list) and len(child_val) == 1 and child_val[0].get('key') in ('OR', 'AND')):
						is_candidate_next_node = False

				if is_candidate_next_node:
					# User preference: avoid Boolean yes conversion in merges
					if next_node.get('val') == 'yes':
						break

				if is_candidate_next_node or is_comment:
					if is_candidate_next_node and _has_text(next_node):
						break
					sequence.append(next_node)
					j += 1
				else:
					break

			node_items = [n for n in sequence if n['type'] == 'node']

			# A comment run after the last negation describes whatever follows the merge, not
			# the merged node, so it stays in the list: '# why' in front of the next branch
			# used to be swallowed into the NAND/NOT (02_scripted_triggers_machine_age.txt,
			# where it then read as the comment of a block it had nothing to do with).
			while len(sequence) > 1 and sequence[-1]['type'] == 'comment':
				sequence.pop()
				j -= 1

			# This conversion always requires a pre-existing 'NOT/NOR/NAND'. A scope block
			# counts as the negation of its positive form as well - scopes are assumed to
			# exist - so 'from = { NOT = { k } }' merges into the NOR/NAND like any leaf.
			if len(node_items) > 1 and any(n.get('key') in NEGATION_LOGIC_KEYS for n in node_items):
				# Merge the sequence into a single NOR/NAND block. A node's comment becomes a
				# full line in front of the children that node contributes, so it ends up exactly
				# where that node was once the positive-form wrapper is flattened.
				combined_children = []
				for item in sequence:
					if item['type'] == 'comment':
						combined_children.append(item)
						continue

					# Popped before the positive form is built, or its copy would carry it too.
					item_comments = _take_comment_nodes([item])
					positive_children = _get_positive_form(item, guaranteed)
					if item_comments:
						first = positive_children[0] if positive_children else None
						if first is not None and first.get('type') == 'node' and isinstance(first.get('val'), list):
							# 'OR = { c d }' from a NOR: the comment goes inside, in front of c and d.
							first['val'] = item_comments + list(first['val'])
						else:
							positive_children = item_comments + positive_children
					cm_open = item.get('_cm_open')
					if cm_open and _carries_comment(positive_children, cm_open):
						# The positive form is (a copy of) the item and already carries the
						# comment, so moving it again would print it twice.
						cm_open = None

					if cm_open and positive_children:
						if len(positive_children) == 1:
							first_child = positive_children[0]
							if first_child['type'] == 'node':
								if isinstance(first_child.get('val'), list): # it's a block
									first_child['_cm_open'] = first_child.get('_cm_open','') + cm_open
								else: # it's a leaf
									first_child['_cm_inline'] = first_child.get('_cm_inline','') + cm_open
							else: # probably a comment, so add cm_open as another comment
								combined_children.append({'type': 'comment', 'val': cm_open.strip()})
						else: # multiple children from _get_positive_form (only from NOT {A B...})
							combined_children.append({'type': 'comment', 'val': cm_open.strip()})

					combined_children.extend(positive_children)

				# In an OR context (OR, NOR, NOT parent), (NOT a) OR (NOT b) becomes NAND { a b }
				# In an AND context (other parents), (NOT a) AND (NOT b) becomes NOR { a b }
				new_key = 'NOR'
				if parent_key in OR_CONTEXT_KEYS:
					new_key = 'NAND'

				new_combined_node = {'key': new_key, 'op': '=',
					'val': combined_children, 'type': 'node'}
				new_list.append(new_combined_node)
				changed = True
				i = j # Move index past the processed sequence
			else:
				# Not enough nodes to merge, or the sequence only contains `key = no` nodes.
				# Append just the first node and let the loop continue normally.
				new_list.append(node)
				i += 1

		if not changed:
			return node_list, changed_any
		changed_any = True
		node_list = new_list

def _flatten_logic_node(node):
	"""Splice nested OR/AND/NOR/NAND children into the block that holds them.

	'OR = { OR = { a b } c }' is 'OR = { a b c }', 'NOR = { OR = { a b } }' the same, and an
	'AND' inside a 'NAND' likewise - the parent is one disjunction or conjunction either way.
	Every splice removes one wrapper, so the scan always ends. It rescans from the same index
	because the children it inserts there may be nested blocks of the same kind.
	"""
	if node.get('type') != 'node' or not isinstance(node.get('val'), list):
		return False
	key = node.get('key')
	if key not in ('OR', 'AND', 'NOR', 'NAND'):
		return False
	changed = False
	i = 0
	while i < len(node['val']):
		child = node['val'][i]
		hoist = False
		if child['type'] == 'node' and isinstance(child.get('val'), list):
			child_key = child.get('key')
			if key in ('AND', 'OR') and child_key == key:
				hoist = True
			elif key == 'NOR' and child_key == 'OR':
				hoist = True
			elif key == 'NAND' and child_key == 'AND':
				hoist = True

		if hoist:
			# Replace the child with its own children, keeping the comments on its braces.
			new_children = []
			if child.get('_cm_open'):
				new_children.append({'type': 'comment', 'val': child.get('_cm_open').strip()})
			new_children.extend(child['val'])
			if child.get('_cm_close'):
				new_children.append({'type': 'comment', 'val': child.get('_cm_close').strip()})
			node['val'][i:i+1] = new_children
			changed = True
			continue
		i += 1
	return changed

def _settle_list(node_list, parent_key, guaranteed):
	"""Fold, combine and merge a finished list until none of the three changes it.

	The walk in 'optimize_node_list' meets every node once, so a 'NOT' a rule creates late in the
	list (a 'NOR' with a single child becomes one, a scope fold wraps a leaf), a block nested in
	a block built after the flatten stage, and a negation a stage splices next to a comparison
	were only settled on the next pass over the whole file: 38% of the files in the vanilla tree
	needed one, and on the biggest event files that pass was 65-77% of the runtime.

	The combine and the merge are skipped inside a logical block ('AND', 'OR', 'NOR', ...) on
	purpose. There the merge absorbs the comparison of an arm into a negation, and a NOR that the
	factoring has to see repeated across the arms of an OR is then no longer repeated: the hoist
	that would pull it out in front of the OR never happens, and the negation is left copied into
	every arm ('marauder_events.txt', 'any_controlled_fleet' - same trigger, +286 bytes for the
	longer spelling). Everywhere else a late look at the list is exactly what is wanted, and it
	is what makes most files settle on the second pass instead of the fourth.
	"""
	changed_any = False
	while True:
		folded = False
		for node in node_list:
			if _fold_not_shapes(node, guaranteed) or _fold_nand_of_negations(node) or _flatten_logic_node(node):
				folded = True
		combined = merged = False
		if parent_key not in EXPLICIT_LOGIC_KEYS:
			node_list, combined = _combine_negations(node_list, parent_key, guaranteed)
			node_list, merged = _merge_negations(node_list, parent_key, guaranteed)
		if not folded and not combined and not merged:
			return node_list, changed_any
		changed_any = True

def _merge_negations(node_list, parent_key, guaranteed):
	"""Merge a negation with the neighbour that belongs inside it, one NOR/NAND at a time.

	'NOT = { x }' beside 'y = no' is 'NOR = { x y = yes }', a run of those is one NOR, and the
	shape is the same whichever side the negation sits on. 'guaranteed' holds the scopes an
	enclosing conjunctive list asserts exist, so a negation may be pushed into a scope block.

	This is the walk at the top of 'optimize_node_list', and again from '_settle_list' once a list
	has been finished - but not inside a logical block, where a late merge works against the
	factoring instead of with it (see '_settle_list').
	"""
	changed_any = False
	# New logic for NOT/comparison/NOR merge
	i = 0
	new_node_list = []
	while i < len(node_list):
		# Look for the start of the pattern: a NOT or NOR node, or a comparison.
		n1 = node_list[i]
		if n1['type'] == 'comment':
			new_node_list.append(n1)
			i += 1
			continue

		# Find next non-comment node
		n2, idx2 = None, -1
		temp_idx = i + 1
		while temp_idx < len(node_list) and node_list[temp_idx]['type'] == 'comment': temp_idx += 1
		if temp_idx < len(node_list):
			n2 = node_list[temp_idx]
			idx2 = temp_idx

		if not n2:
			new_node_list.append(n1)
			i += 1
			continue

		n1k = n1.get('key')
		n2k = n2.get('key')
		is_n1_logic = n1k in ('NOT', 'NOR')
		# User preference: A node is a merge candidate if it's a 'no' boolean OR a numerical comparison
		is_n1_comp = _negate_numerical_comparison_recursively(n1, dry_run=True, guaranteed_scopes=guaranteed)
		is_n2_comp = _negate_numerical_comparison_recursively(n2, dry_run=True, guaranteed_scopes=guaranteed)
		is_n2_logic = n2k in ('NOT', 'NOR')

		# Case 1: (NOT/NOR) then (comparison/no)
		if is_n1_logic and is_n2_comp and parent_key not in ('OR', 'NOR') and not _has_text(n1) and n2k not in ('limit', 'trigger'):
			v2 = n2.get('val', '')
			# User preference: Allow merging 'no' (becomes 'yes' inside), block 'yes' (becomes double negation 'no' inside)
			if v2 and (v2 == 'no' or v2 not in ('yes', 'no')):
				# Potential 3-node pattern: (NOT/NOR) (comp) (NOT/NOR)
				n3, idx3 = None, -1
				temp_idx = idx2 + 1
				while temp_idx < len(node_list) and node_list[temp_idx]['type'] == 'comment': temp_idx += 1
				if temp_idx < len(node_list):
					n3 = node_list[temp_idx]
					idx3 = temp_idx

				if n3 and n3.get('key') in ('NOT', 'NOR'): # 3-node merge
					negated_comp_node = copy.deepcopy(n2)
					_negate_numerical_comparison_recursively(negated_comp_node, guaranteed_scopes=guaranteed)
					if '_cm_inline' in n2: negated_comp_node['_cm_inline'] = n2['_cm_inline']
					new_nor_children = []
					children = _nor_children(n1)
					if children is None and isinstance(n1.get('val'), list):
						children = n1['val']
					new_nor_children.extend(children or [])
					for c_idx in range(i + 1, idx2): new_nor_children.append(node_list[c_idx])
					new_nor_children.append(negated_comp_node)
					for c_idx in range(idx2 + 1, idx3): new_nor_children.append(node_list[c_idx])
					children = _nor_children(n3)
					if children is None and isinstance(n3.get('val'), list):
						children = n3['val']
					new_nor_children.extend(children or [])
					new_nor_node = {'key': 'NOR', 'op': '=', 'val': new_nor_children, 'type': 'node'}
					new_node_list.append(new_nor_node)
					changed_any = True
					i = idx3 + 1
					continue
				else: # 2-node merge
					negated_comp_node = copy.deepcopy(n2)
					_negate_numerical_comparison_recursively(negated_comp_node, guaranteed_scopes=guaranteed)
					if '_cm_inline' in n2: negated_comp_node['_cm_inline'] = n2['_cm_inline']
					new_nor_children = []
					children = _nor_children(n1)
					if children is None and isinstance(n1.get('val'), list):
						children = n1['val']
					new_nor_children.extend(children or [])
					for c_idx in range(i + 1, idx2): new_nor_children.append(node_list[c_idx])
					new_nor_children.append(negated_comp_node)
					new_nor_node = {'key': 'NOR', 'op': '=', 'val': new_nor_children, 'type': 'node'}
					new_node_list.append(new_nor_node)
					changed_any = True
					i = idx2 + 1
					continue

		# Case 2: (comparison/no) then (NOT/NOR)
		elif is_n1_comp and is_n2_logic and parent_key not in ('OR', 'NOR') and not _has_text(n2) and n1k not in ('limit', 'trigger'):
			v1 = n1.get('val', '')
			# User preference: Allow merging 'no' (becomes 'yes' inside), block 'yes' (becomes double negation 'no' inside)
			if v1 and (v1 == 'no' or v1 not in ('yes', 'no')):
				negated_comp_node = copy.deepcopy(n1)
				_negate_numerical_comparison_recursively(negated_comp_node, guaranteed_scopes=guaranteed)
				if '_cm_inline' in n1: negated_comp_node['_cm_inline'] = n1['_cm_inline']
				new_nor_children = [negated_comp_node]
				for c_idx in range(i + 1, idx2): new_nor_children.append(node_list[c_idx])
				children = _nor_children(n2)
				if children is None and isinstance(n2.get('val'), list):
					children = n2['val']
				new_nor_children.extend(children or [])
				new_nor_node = {'key': 'NOR', 'op': '=', 'val': new_nor_children, 'type': 'node'}
				new_node_list.append(new_nor_node)
				changed_any = True
				# Rescan from the start: the NOR that was just built is now the neighbour of the
				# comparison written before the one this case matched, and that one belongs inside
				# too (a run of comparisons in front of a NOR is one conjunction). Walking on from
				# 'idx2' merged exactly one leaf per pass, so 'origin_events_cosmic_storms.txt' -
				# eight 'resource_stockpile_compare' leaves in front of the NOR an 'if' fold left
				# behind - needed a second save before it stopped changing. Each rescan drops one
				# node, so this terminates.
				node_list = new_node_list + node_list[idx2 + 1:] # 'idx2' is the NOR itself
				new_node_list = []
				i = 0
				continue

		new_node_list.append(node_list[i])
		i += 1

	node_list = new_node_list
	# End of new logic
	return node_list, changed_any

def _repair_dead_nor_scopes(node_list):
	"""Repair the leftover 'NOR = { exists = X  X = { C.. } .. }' nodes of this list, in place.

	Returns True when a node was rewritten. Called at the top of 'optimize_node_list', before the
	conditional rewrites: the empty-body fold would otherwise negate such a NOR first and, taking
	the NOR's positive form, turn the whole condition into an OR - the one reading that loses
	every child ('paragon_effects.txt', 'set_starting_governor_effect').

	Only the dead pair moves: 'NOR = { exists = X  X = { C.. } }' is the rename of a negated,
	guarded block ('NOT = { exists = X  X = { C.. } }', i.e. 'not(E and C)'), which older versions
	wrote as a NOR. The pair is put back together as the conjunction it is and the NOR around it
	does the negating - 'NOR = { AND = { exists = X  X = { C.. } } .. }', or, with safe
	navigation, 'NOR = { X? = { C.. } .. }'. The children that are not part of a pair stay as
	they were: they were conditions of the NOR, not of the pair.
	"""
	# --- REPAIR 'NOR = { exists = X  X = { C.. } }' ---
	# Flipping the block instead and wrapping it as 'X? = { NOT = { C.. } }' negated the other
	# half of the pair ('E and C' for 'not(E and C)'). Every mode repairs it.
	if _ACTIVE_SAFE_NAV not in ('fold', 'revert', 'ignore'):
		return False
	changed = False
	idx = 0
	while idx < len(node_list):
		node = node_list[idx]
		if node.get('type') != 'node' or str(node.get('key', '')) != 'NOR':
			idx += 1
			continue
		pairs = _dead_nor_scope_block(node)
		if not pairs:
			idx += 1
			continue
		names = ', '.join(name for name, _block, _guard in pairs)
		replacement = {}
		paired_blocks = set()
		for name, block, guard in pairs:
			# A guard's own comments move onto the block's opening brace.
			carried = []
			if isinstance(guard.get('val'), list):
				carried = [c for c in guard['val'] if c.get('type') == 'comment']
			for meta in ('_cm_inline', '_cm_open', '_cm_close'):
				text = guard.get(meta)
				if text and not _carries_comment([block], text):
					block['_cm_open'] = block.get('_cm_open', '') + text
			paired_blocks.add(id(block))
			if _ACTIVE_SAFE_NAV == 'fold':
				# 'X? = { C.. }' already reads 'E and C', which is exactly what the NOR has to
				# negate: the pair collapses into that one child.
				block['key'] = name + '?'
				replacement[id(guard)] = carried + [block]
			else:
				# Nothing to fold into without the '?': the pair keeps its conjunction and the NOR
				# around it negates the whole of it.
				pair = {'key': 'AND', 'op': '=', 'val': carried + [guard, block], 'type': 'node'}
				replacement[id(guard)] = [pair]
		new_val = []
		for child in node['val']:
			if id(child) in replacement:
				new_val.extend(replacement[id(child)])
			elif id(child) in paired_blocks:
				continue
			else:
				new_val.append(child)
		node['val'] = new_val
		# With nothing else in the NOR its one child turns it into a NOT, and that fold spells
		# the pair as the NAND of its two conditions - tag that conversion, and only that one.
		if (WITH_VFIX and _ACTIVE_SAFE_NAV != 'fold'
				and len([c for c in new_val if c.get('type') == 'node']) == 1):
			node['_cm_open'] = node.get('_cm_open', '') + ' # Vfix'
		changed = True
		print(f"Repaired dead NOR around {names}", file=sys.stderr)
		idx += 1
	return changed

def optimize_node_list(node_list, parent_key=None, level=0, scope_context=None, guaranteed_scopes=None, if_implication_context=None, break_is_local=True):
	changed_any = False
	# Inside an 'allow'-like trigger block a conditional is rewritten as an OR implication.
	parent_key = str(parent_key or '')
	in_if_implication = bool(if_implication_context) or parent_key in TRIGGER_CONTEXT_SCOPES
	# A *direct* child of a tooltip wrapper ('IF_IMPLICATION_EXCEPTION_KEYS': 'custom_tooltip',
	# 'text') keeps its conditional: folding it would move the display into an OR branch. Only that
	# one list - a trigger nested deeper inside the tooltip (a scope block, a hidden_trigger, a
	# quantifier) is ordinary trigger script and is folded as usual. A two-child disjunction there
	# is written back as the 'if' it means only when the dev option asks for it
	# ('_revert_disjunction_to_if', CONVERT_TOOLTIP_DISJUNCTION_TO_IF).
	in_tooltip_wrapper = parent_key.lower() in IF_IMPLICATION_EXCEPTION_KEYS
	# Scopes an enclosing conjunctive list already asserts exist ('exists = X',
	# 'X? = { ... }'). A negation may only be pushed into a scope block when the scope
	# is known to be there, otherwise the block has to keep its own existence check.
	guaranteed = set(guaranteed_scopes or ())
	if (parent_key not in GUARD_INHERIT_BLOCKED
			and not parent_key.startswith(TRIGGER_QUANTIFIER)
			and not parent_key.startswith(EFFECT_QUANTIFIER)):
		# In an ANDed list every child has to hold, so a guard anywhere in the list
		# covers its siblings too. Inside OR/NOR/quantifier lists the children are
		# ORed or counted instead, and a guard proves nothing about its siblings.
		guaranteed |= _collect_scope_guards(node_list)
	# New logic for NOT/comparison/NOR merge
	node_list, merged_any = _merge_negations(node_list, parent_key, guaranteed)
	if merged_any:
		changed_any = True

	# The dead-NOR leftovers are repaired before any conditional rewrite: the empty-body fold
	# negates a limit by taking its node's positive form, and for a NOR that turns the whole
	# condition into an OR, which loses every child ('paragon_effects.txt').
	if _repair_dead_nor_scopes(node_list):
		changed_any = True

	# Hoist contents of AND blocks if they are directly inside an implicit AND block.
	# Most scopes are implicit ANDs, so we apply this unless the parent is an explicit logical block.
	if parent_key not in EXPLICIT_LOGIC_KEYS:
		new_node_list = []
		was_changed = False
		for node in node_list:
			if node['type'] == 'node' and node.get('key') == 'AND' and isinstance(node.get('val'), list):
				new_node_list.extend(node['val'])
				was_changed = True
			else:
				new_node_list.append(node)

		if was_changed:
			node_list = new_node_list
			changed_any = True
			print(f"Hoisted children from AND block inside {parent_key} block", file=sys.stderr)

	# Safely merge sibling scopes like OR and AND, depending on the parent
	merged_list = []
	keys_to_merge_indices = {}
	if parent_key and parent_key != 'calc_true_if':
		for node in node_list:
			if node['type'] == 'node' and isinstance(node.get('val'), list):
				key = node.get('key')
				can_merge = False
				adjacent_only = False
				if parent_key not in ('OR', 'NOR'):
					if key == 'AND':
						can_merge = True
					elif key == 'hidden_effect':
						# 'hidden_effect' holds an effect sequence, so the order is the meaning: only a
						# run that follows directly ('hidden_effect = { A }' right after
						# 'hidden_effect = { B }') is joined - merging across another statement would
						# move effects before or after it.
						can_merge = True
						adjacent_only = True
					elif CAN_MERGE_SCOPES and level >= 2 and key != 'planet' and SCOPES_RE.match(key):
						can_merge = True
				elif key == 'OR':
					can_merge = True

				target_node_index = keys_to_merge_indices.get(key)
				if can_merge and adjacent_only and target_node_index != len(merged_list) - 1:
					# The block of the same key is not the one right in front of this one (a
					# statement or a comment sits between them) - this one starts a new run.
					target_node_index = None
				if can_merge and target_node_index is not None:
					# Move preceding comments inside the merged block
					preceding = node.get('_cm_preceding', [])
					if preceding:
						# Remove them from the end of merged_list (they were added as separate comment nodes)
						for _ in range(len(preceding)):
							if merged_list and merged_list[-1]['type'] == 'comment':
								merged_list.pop()
						# Add them as comment nodes to the beginning of the new content
						for c_text in preceding:
							merged_list[target_node_index]['val'].append({'type': 'comment', 'val': c_text})

					merged_list[target_node_index]['val'].extend(node['val'])
					changed_any = True
				else:
					# Reset for this key, as it's not in a mergeable context or is the first of its kind
					keys_to_merge_indices[key] = len(merged_list)
					merged_list.append(node)
			else:
				merged_list.append(node)

		if changed_any:
			node_list = merged_list

	# --- Flatten nested OR/AND/NOR/NAND blocks ---
	for node in node_list:
		if _flatten_logic_node(node):
			changed_any = True
	# Combine consecutive NOTs, 'no' values, and NORs/NANDs into a single block.
	node_list, combined = _combine_negations(node_list, parent_key, guaranteed)
	if combined:
		changed_any = True

	# --- TRIGGER CONDITIONAL IN A TRIGGER BLOCK ---
	# In a trigger list 'if = { limit = L body }' means 'L implies body', i.e.
	# 'OR = { NOT = { L } body }', which is the form the script conversion writes for
	# 'allow', 'potential', 'destroy_trigger' and 'trigger' blocks (TRIGGER_CONTEXT_SCOPES).
	# A list that ORs its children reads the same conditional differently: a limit that is false
	# leaves that list its own default, false, so there the conditional is 'AND = { L body }'
	# ('_if_conjunction_node', OR_CONTEXT_KEYS).
	# A container we know nothing about (a scripted trigger and the like) is judged by the
	# conditional itself: when its limit and body can only be trigger script, the
	# implication is the right reading and the safe navigation operator is not. Conditional
	# chains with 'else'/'else_if' cannot be expressed as one OR and keep their form;
	# effect-side conditionals are never touched (they are not trigger context).
	trigger_container = in_if_implication and scope_context == 'trigger'
	# 'scope_context == trigger' also covers containers named '*_trigger', and None means
	# we know nothing about the container at all (a plain custom block).
	# 'scope_context == effect' is here for the empty-bodied if/else fold alone - the trigger
	# rewrites below guard themselves against it, since an OR of effects is not effect script.
	if CONDITIONAL_CONVERSIONS and not in_tooltip_wrapper and (trigger_container or scope_context in (None, 'trigger', 'effect')):
		idx = 0
		while idx < len(node_list):
			node = node_list[idx]
			if node.get('type') != 'node' or node.get('key') != 'if' or node.get('op') != '=':
				idx += 1
				continue
			# The common case: a trigger 'if' with a body becomes 'OR = { NOT = { L } body }' - the
			# implication. In a list that ORs its children ('OR_CONTEXT_KEYS') it becomes the
			# conjunction 'AND = { L body }' instead: the limit goes in as written, nothing is
			# negated.
			has_else = _has_following_else(node_list, idx)
			if ((trigger_container or _if_condition_guesses_trigger(node))
					and scope_context != 'effect' and not has_else):
				if parent_key in OR_CONTEXT_KEYS:
					folded = _if_conjunction_node(node)
					message = "Rewrote trigger if into AND conjunction"
				else:
					folded = _if_implication_node(node, guaranteed)
					message = "Rewrote trigger if into OR implication"
				if folded is not None:
					node_list[idx] = folded
					changed_any = True
					print(message, file=sys.stderr)
					idx += 1
					continue
			# A trigger 'if' with an 'else' picks a branch - 'L and B, or not L and C'. Worth turning
			# back into that OR when the branches share a condition, because the hoist then factors
			# it out and the resolution rules finish the job ('story_events.txt' story.2: an if/else an
			# earlier build wrote folds to 'NOR = { G  AND = { S X } }'). Without a shared condition
			# the OR would be folded straight back, so the helper refuses it.
			if has_else and scope_context != 'effect' and (trigger_container or _if_condition_guesses_trigger(node)):
				else_node, else_index, between = None, None, False
				for j in range(idx + 1, len(node_list)):
					if node_list[j].get('type') == 'comment':
						between = True
						continue
					if (not between and str(node_list[j].get('key', '')) == 'else'
							and isinstance(node_list[j].get('val'), list)):
						else_node, else_index = node_list[j], j
					break
				merged = (_trigger_if_else_or(node, else_node, guaranteed)
					if else_node is not None else None)
				if merged is not None:
					node_list[idx] = merged
					del node_list[else_index]
					changed_any = True
					print("Rewrote a trigger if/else into the OR it picks between", file=sys.stderr)
					idx += 1
					continue
			# Rare: an 'if' with an empty body followed by an 'else' is 'L OR B' in trigger
			# scope (an empty body is true). Checked only once the rewrite above did not fire
			# and an 'else' actually follows.
			if has_else:
				empty = _empty_body_if_else(node_list, idx)
				if empty is not None:
					# The else body decides which spelling applies. An effect pair runs the
					# body when the limit is false, so it becomes one 'if' with a negated limit -
					# 'L OR B' is trigger script and would be invalid there. Only the body is
					# scanned for that: a limit is trigger script by definition, so including it
					# would make every pair look like a trigger.
					body_hint = _body_scan_hint([c for c in empty['else_children'] if c['type'] == 'node'])
					if scope_context == 'effect' or body_hint == 'effect':
						limit_comments = [c for c in empty['limit_children'] if c['type'] == 'comment']
						limit_nodes = [c for c in empty['limit_children'] if c['type'] == 'node']
						negated = None
						if len(limit_nodes) == 1 and _is_negation_node(limit_nodes[0]):
							# A limit that already is a negation goes through its positive form,
							# so the fold never stacks 'NOT' on 'NOT' or on a 'NOR'/'NAND'.
							positive = _get_positive_form(limit_nodes[0], guaranteed)
							if positive:
								negated = limit_comments + positive
						if negated is None:
							# Several limit conditions are AND'd, so their negation is the 'NAND'
							# spelling - never a 'NOT', which reads as 'none of them'.
							negated = limit_comments + [_not_node(limit_nodes)]
						new_limit = {'key': 'limit', 'op': '=', 'val': negated, 'type': 'node'}
						node_list[idx]['val'] = [new_limit] + empty['between'] + empty['else_children']
						del node_list[idx + 1:empty['else_idx'] + 1]
						# Prose inside the emptied body described *that* body ('Do nothing, the leader
						# already matches'); the fold has turned the pair upside down, so it goes with
						# the body. A line that reads as disabled script is kept above the conditional,
						# where it used to be - this is the one conversion that drops a comment.
						kept = [c for c in empty['body_comments']
							if _looks_like_script(c.get('val', ''))]
						if kept:
							node_list[idx:idx] = kept
							idx += len(kept)
						changed_any = True
						print("Folded empty-bodied effect if/else into one if", file=sys.stderr)
						idx += 1
						continue
					if scope_context != 'effect' and (trigger_container
							or _body_scan_hint(empty['trigger_nodes']) == 'trigger'):
						node_list[idx] = empty['or']
						del node_list[idx + 1:empty['else_idx'] + 1]
						kept = [c for c in empty['body_comments']
							if _looks_like_script(c.get('val', ''))]
						if kept:
							node_list[idx:idx] = kept
							idx += len(kept)
						changed_any = True
						print("Folded empty-bodied trigger if/else into an OR", file=sys.stderr)
						idx += 1
						continue
			idx += 1

	# --- DISSOLVE A LONE 'if' INSIDE AN EFFECT ITERATOR ---
	# 'every_country = { if = { limit = L body } }' runs 'body' for exactly the members that
	# match L, which is what the iterator's own 'limit' says: 'every_country = { limit = L body }'.
	# Only an iterator (every_*/ordered_*/random_*, minus the weight tables and name lists that
	# share the 'random_' prefix) whose only script is such an 'if' is rewritten - an 'else'
	# would have to run for the members the limit rejects, so the pair stays where it is.
	if CONDITIONAL_CONVERSIONS:
		for iterator in node_list:
			if iterator.get('type') != 'node' or not isinstance(iterator.get('val'), list):
				continue
			iter_key = str(iterator.get('key', ''))
			if not iter_key.startswith(EFFECT_QUANTIFIER) or iter_key in EFFECT_ITERATOR_NON_SCOPES:
				continue
			inner = [c for c in iterator['val'] if c.get('type') == 'node']
			own_limit = next((c for c in inner
				if c.get('key') == 'limit' and isinstance(c.get('val'), list)), None)
			rest = [c for c in inner if c is not own_limit]
			if len(rest) != 1:
				continue
			if_node = rest[0]
			if if_node.get('key') != 'if' or if_node.get('op') != '=' or not isinstance(if_node.get('val'), list):
				continue
			# That lone if may hold nothing but another if - merge those first, so the iterator's
			# new limit carries every condition instead of leaving the inner one in its body
			# ('every_country = { if = { limit = A  if = { limit = B  body } } }').
			if_idx = next(k for k, child in enumerate(iterator['val']) if child is if_node)
			while _merge_nested_if(iterator['val'], if_idx):
				changed_any = True
			limit_node = next((c for c in if_node['val'] if c.get('type') == 'node'
				and c.get('key') == 'limit' and isinstance(c.get('val'), list)), None)
			body = [c for c in if_node['val'] if c.get('type') == 'node' and c is not limit_node]
			if limit_node is None or not body:
				continue
			for meta in ('_cm_open', '_cm_inline'):
				if meta in if_node:
					limit_node[meta] = if_node.pop(meta) + limit_node.get(meta, '')
			if '_cm_close' in if_node:
				body[-1]['_cm_close'] = if_node.pop('_cm_close') + body[-1].get('_cm_close', '')
			# An iterator that already has a 'limit' keeps it: A (the iterator's own) and B (the
			# if's) are both filters over the same members, so the body runs for 'A and B' either
			# way - the two limits merge into one. That holds for every_*/ordered_*, which visit
			# every matching member; 'random_*' picks one member and only then tests B, so there
			# the choice itself is part of the meaning and the pair is left as written (an if's
			# limit cannot be moved into a 'limit' that is already there).
			if own_limit is not None:
				if not iter_key.startswith(('every_', 'ordered_')):
					continue
				merged = list(own_limit.get('val') or [])
				merged.extend(_take_comment_nodes([limit_node]))
				merged.extend(limit_node.get('val') or [])
				own_limit['val'] = merged
				own_limit.pop('_fp', None)
			dissolved = []
			for child in iterator['val']:
				if child is if_node:
					dissolved.extend(c for c in if_node['val']
						if own_limit is None or c is not limit_node)
				else:
					dissolved.append(child)
			iterator['val'] = dissolved
			iterator.pop('_fp', None)
			changed_any = True
			print(f"Dissolved the lone if of {iter_key} into the iterator's limit", file=sys.stderr)

	# --- NESTED 'if': THE OUTER BODY HOLDS NOTHING BUT THE INNER ONE ---
	# 'if = { limit = A  if = { limit = B  body } }' is '(A and B) implies body' in trigger script
	# and 'run body when A and B both hold' in effect script, so the limits merge into one and the
	# double evaluation goes away. 'else'/'else_if' on either conditional keeps it as written - those
	# branches cover 'the limit is false', which a merged limit can no longer express.
	if CONDITIONAL_CONVERSIONS:
		idx = 0
		while idx < len(node_list):
			if _merge_nested_if(node_list, idx):
				changed_any = True
				continue # the merged conditional sits at 'idx' now - look at it again
			idx += 1

	# --- FOLD COMPLEMENTARY OR BRANCHES INTO IF/ELSE ---
	# 'OR = { AND = { A ...B }  AND = { not A ...C } }' is 'if A then B else C', which only
	# evaluates A once. Trigger-side; the if/else keeps its form (the implication rewrite
	# above skips a conditional that has a following else).
	#
	# Before that, an OR (or NOR) whose arms are the full expansion of 'exactly one of
	# {A, B, ...}' is not an if/else at all - it is a count - so it folds into one
	# 'calc_true_if' (or the version-safe OR/NAND pair) and the if/else rule never sees it.
	# 'calc_true_if' is a trigger like OR itself, so this stays trigger-side too.
	i = 0
	# Runs while either switch is on - the 'exactly one' fold has its own one
	# (--no-calc-true-if-conversions), the if/else fold the conditional one.
	while (CONDITIONAL_CONVERSIONS or CALC_TRUE_IF_CONVERSIONS) and i < len(node_list):
		or_node = node_list[i]
		negated_xor = False
		if (or_node.get('type') == 'node' and or_node.get('key') == 'NOT'
				and isinstance(or_node.get('val'), list)
				and not any(or_node.get(meta) for meta in ('_cm_open', '_cm_inline', '_cm_close'))):
			# 'NOT = { OR = { <arms> } }' says the same as 'NOR = { <arms> }'; normally the
			# merge above has spelled it that way already, but a surviving NOT form counts too.
			inner = [c for c in or_node['val'] if c.get('type') == 'node']
			if (len(inner) == 1 and inner[0].get('key') == 'OR' and isinstance(inner[0].get('val'), list)
					and not any(c.get('type') == 'comment' for c in or_node['val'])):
				or_node = inner[0]
				negated_xor = True
		if or_node.get('type') != 'node' or or_node.get('key') not in ('OR', 'NOR'):
			i += 1
			continue
		if or_node.get('key') == 'NOR':
			negated_xor = True
		if CALC_TRUE_IF_CONVERSIONS and (trigger_container or scope_context in (None, 'trigger')):
			xor_node = (_xor_to_calc_true_if(or_node, negated_xor)
					if _ACTIVE_XOR_FORM == 'calc_true_if' else _xor_to_or_nand(or_node, negated_xor))
			if xor_node is not None:
				node_list[i] = xor_node
				changed_any = True
				print("Folded an 'exactly one' conditional into "
						+ ('calc_true_if' if _ACTIVE_XOR_FORM == 'calc_true_if' else 'OR/NAND'), file=sys.stderr)
				i += 1
				continue
		if not CONDITIONAL_CONVERSIONS:
			i += 1
			continue
		if or_node.get('key') != 'OR':
			i += 1
			continue
		# An arm the factoring above emptied ('AND = { NOT S }') is just that node; spliced, the
		# OR has the shape the OR block below reduces to a NAND, and the if/else fold no longer
		# matches it (it needs two AND arms).
		if _splice_single_item_arms(or_node):
			changed_any = True
			i += 1
			continue
		folded = _or_to_if_else(or_node)
		if folded is None:
			i += 1
			continue
		replacement = [folded['if']]
		if folded.get('else') is not None:
			replacement.append(folded['else'])
		node_list[i:i + 1] = replacement
		changed_any = True
		print("Folded complementary OR branches into if/else", file=sys.stderr)
		i += len(replacement)

	# --- A TWO-BRANCH DISJUNCTION DIRECTLY IN A TOOLTIP IS WRITTEN AS A CONDITIONAL -------------
	# Dev option ('CONVERT_TOOLTIP_DISJUNCTION_TO_IF', off by default): a direct child of a tooltip
	# wrapper is spelled the way vanilla writes it there - as an 'if' ('_revert_disjunction_to_if').
	# It runs after the folds above so a complementary OR pair still becomes the if/else it is, not
	# the cruder implication. A trigger nested deeper in the tooltip is ordinary trigger script and
	# is not touched here.
	if CONVERT_TOOLTIP_DISJUNCTION_TO_IF and CONDITIONAL_CONVERSIONS and in_tooltip_wrapper and scope_context in (None, 'trigger'):
		if _revert_disjunction_to_if(node_list, parent_key):
			changed_any = True

	# --- 'EXACTLY ONE' WRITTEN AS A TRIGGER IF/ELSE ---------------------------------------------
	# The same expression the OR arms above fold into, spelled as a conditional pair - the shape
	# an earlier build of this tool wrote for it, and a shape hand-written files use. In trigger
	# script 'if = { limit = { A } B } else = { C }' means '(A then B) and (not A then C)', which
	# counts once C negates B (see '_trigger_if_else_xor'). Only a trigger position folds: in an
	# effect the pair just runs one of two bodies and has no count reading.
	if CALC_TRUE_IF_CONVERSIONS and (trigger_container or scope_context in (None, 'trigger')):
		i = 0
		while i < len(node_list):
			node = node_list[i]
			if node.get('type') != 'node' or node.get('key') != 'if' or node.get('op') != '=':
				i += 1
				continue
			xor = _trigger_if_else_xor(node_list, i)
			if xor is None:
				i += 1
				continue
			members, negated = xor
			if scope_context is None and not trigger_container and _body_scan_hint(members) != 'trigger':
				# Nothing known about the container: the two conditions decide - trigger-only
				# ones make this the implication shorthand, effect ones an effect conditional.
				i += 1
				continue
			replacement = _xor_replacements(members, negated)
			if replacement is None:
				i += 1
				continue
			node_list[i:i + 2] = replacement
			changed_any = True
			print("Folded an if/else 'exactly one' conditional into "
					+ ('calc_true_if' if _ACTIVE_XOR_FORM == 'calc_true_if' else 'OR/NAND'), file=sys.stderr)
			i += len(replacement)

	# --- IF/ELSE CHAIN: drop a conditional whose limit is the opposite of the previous one ---
	# 'if = { limit = L body1 }' followed by 'if/else_if = { limit = NOT L body2 }' fires
	# exactly one of the two bodies (L and NOT L are complementary), so the second limit is
	# redundant: it becomes 'else'. Effect-side only ('scope_context' None or 'effect'): in a
	# trigger list an 'if' is the implication shorthand and an 'else' would be meaningless.
	# The negated scope block form ('from = { NOT = { X } }') is accepted too - the formatter
	# treats every scope as existing.
	if scope_context in (None, 'effect'):
		i = 0
		while i < len(node_list):
			node = node_list[i]
			if (node.get('type') != 'node' or node.get('op') != '='
					or node.get('key') not in ('if', 'else_if')):
				i += 1
				continue
			# In a container we know nothing about, an 'if' whose body is trigger-only is the
			# trigger implication handled above, not an effect conditional - leave it alone.
			if scope_context is None and _if_condition_guesses_trigger(node):
				i += 1
				continue
			first = _conditional_limit_and_body(node)
			if first is None:
				i += 1
				continue
			# Find the next non-comment sibling.
			j = i + 1
			while j < len(node_list) and node_list[j].get('type') == 'comment':
				j += 1
			if j >= len(node_list):
				break
			nxt = node_list[j]
			if (nxt.get('type') != 'node' or nxt.get('op') != '='
					or nxt.get('key') not in ('if', 'else_if')):
				i += 1
				continue
			if scope_context is None and _if_condition_guesses_trigger(nxt):
				i += 1
				continue
			second = _conditional_limit_and_body(nxt)
			if second is None or not any(c.get('type') == 'node' for c in second['body']):
				i += 1
				continue
			# 'else' must end the chain: a following 'else_if'/'else' would be orphaned.
			if _has_following_else(node_list, j):
				i += 1
				continue
			if not _limits_are_negations(first['limit'], second['limit']):
				i += 1
				continue
			# The second limit is dropped, so it must carry no comments of its own (a comment
			# sitting before 'limit' is a sibling node and survives via 'body'; '_cm_preceding'
			# points at those very nodes).
			limit_node = second['limit_node']
			if any(limit_node.get(m) for m in ('_cm_inline', '_cm_open', '_cm_close')):
				i += 1
				continue
			if any(c.get('type') == 'comment' for c in limit_node.get('val', [])):
				i += 1
				continue
			# 'exists = event_target:X' is checked again after the first body, which may just have
			# set (save_event_target_as) or cleared X - so 'not exists X' and 'exists X' are not
			# complementary there and the second conditional has to stay an 'if'. An 'else_if'
			# cannot run once the first branch did, so it is safe to fold (see the TODO this
			# replaces). The same holds for the names the first body writes and the second limit
			# tests, whatever kind they are ('_setup_block_guard') - but only for a second 'if':
			# an 'else_if' already means 'only if the one before it did not run', so nothing moves
			# and its limit is merely redundant.
			if nxt.get('key') == 'if' and _mentions_event_target_exists(second['limit']):
				i += 1
				continue
			if nxt.get('key') == 'if' and _setup_block_guard(first, second):
				i += 1
				continue
			nxt['key'] = 'else'
			nxt['val'] = second['body']
			nxt.pop('_fp', None)
			changed_any = True
			print("Folded opposite conditional into else", file=sys.stderr)
			i = j + 1

	# --- IF/IF CHAIN: the second conditional negates one conjunct of the first -----------------
	# 'if = { limit = { A B } body1 }' + 'if = { limit = { NOT = { A } } body2 }': A and its
	# negation are complementary, so the second conditional can move in front and the first
	# becomes 'else_if' without A. That drops the trigger leaf A (it is evaluated once, by the
	# 'if') and reads as one chain. Effect-side only, like the else fold above, and only with
	# the conditional conversions on: reordering effect execution is safe only because the two
	# bodies are mutually exclusive.
	if CONDITIONAL_CONVERSIONS and scope_context in (None, 'effect'):
		i = 0
		while i < len(node_list):
			first_cond = node_list[i]
			if (first_cond.get('type') != 'node' or first_cond.get('op') != '='
					or first_cond.get('key') != 'if'):
				i += 1
				continue
			if scope_context is None and _if_condition_guesses_trigger(first_cond):
				i += 1
				continue
			first = _conditional_limit_and_body(first_cond)
			# A single condition means the negated case is the plain 'else' fold above - but one NOR
			# conjunct carries several negated conditions at once, which is what the always-on NOR
			# merging leaves behind, and the chain can still be formed from it.
			if first is None or (len(first['limit']) < 2
					and not any(_is_open_nor(c) and len(c['val']) > 1 for c in first['limit'])):
				i += 1
				continue
			# The next 'if', stepping over comment lines: the two branches swap in place, so
			# those comments stay exactly where they are.
			j = i + 1
			while j < len(node_list) and node_list[j].get('type') == 'comment':
				j += 1
			if j >= len(node_list) or node_list[j].get('type') != 'node':
				i += 1
				continue
			second_cond = node_list[j]
			if second_cond.get('op') != '=' or second_cond.get('key') != 'if':
				i += 1
				continue
			if scope_context is None and _if_condition_guesses_trigger(second_cond):
				i += 1
				continue
			second = _conditional_limit_and_body(second_cond)
			# The negating conditional must be the whole condition ('not A', not 'not A and x'),
			# and it has to have a body to take the 'if' of the chain.
			if second is None or len(second['limit']) != 1:
				i += 1
				continue
			# A limit that tests the absence of a name whose presence the next limit tests is the
			# 'create it if it is missing' idiom: the first body sets up what the second one reads,
			# so the pair keeps its order and the leaf stays where it is ('marauder_events.txt',
			# marauder.560 - the initializer ended up as the last else_if of the chain and the block
			# behind it ran without the event target it needs).
			if _setup_block_guard(first, second):
				i += 1
				continue
			if not any(c.get('type') == 'node' for c in second['body']):
				i += 1
				continue
			negated_idx = -1
			for idx, cond in enumerate(first['limit']):
				if _limits_are_negations([cond], second['limit']):
					negated_idx = idx
					break
			# The condition is often wrapped in a NOR by the time a file has been formatted once: the
			# always-on NOR merging turns 'is_colony = no  is_star = no  NOT = { ... }' into
			# 'NOR = { is_colony = yes  is_star = yes  ... }', and that NOR is one conjunct. Its
			# children are the negated leaves, so the one that equals the second limit is the condition
			# this reorder is after ('cosmic_storms_events_1.txt', cstorms.8500 - without this the chain
			# could only be formed on a pristine file).
			nor_idx, nor_leaf = -1, None
			if negated_idx == -1:
				for idx, cond in enumerate(first['limit']):
					if not _is_open_nor(cond):
						continue
					for leaf in cond['val']:
						if not nodes_are_equal(leaf, second['limit'][0]):
							continue
						# The leaf goes, so any comment written on it would go with it
						# ('caravaneer_scripted_effects.txt': 'has_country_flag = fleet2deal8 # Unique
						# Planetary Deposit'). A comment on the NOR itself or on another child stays
						# with the block, which survives - and when this leaf is the only child the block
						# does not survive, so then its comments matter too.
						if any(leaf.get(m) for m in ('_cm_open', '_cm_inline', '_cm_close', '_cm_preceding')):
							break
						if len(cond['val']) == 1 and any(cond.get(m) for m in (
								'_cm_open', '_cm_inline', '_cm_close', '_cm_preceding')):
							break
						nor_idx, nor_leaf = idx, leaf
						break
					if nor_leaf is not None:
						break
			if negated_idx == -1 and nor_leaf is None:
				i += 1
				continue
			# A following 'else_if'/'else' belongs to the second conditional and would be
			# orphaned once that one becomes the 'if' of the chain.
			if _has_following_else(node_list, j):
				i += 1
				continue
			# Comments do not stop the reorder: both conditionals and both limits are kept (only the
			# dropped condition leaves its list), so a comment on a brace or on another condition stays
			# where it is. Only a comment written on the condition that goes would go with it.
			if nor_leaf is not None:
				nor_node = first['limit'][nor_idx]
				remaining = [c for c in nor_node['val'] if c is not nor_leaf]
				negated_leaf = nor_leaf
				if not remaining:
					# The NOR said nothing else: the whole conjunct goes.
					first['limit_node']['val'] = [c for c in first['limit_node']['val'] if c is not nor_node]
				elif len(remaining) == 1:
					# 'NOR = { x }' is 'NOT = { x }', which is what is left of the conjunct.
					nor_node['key'] = 'NOT'
					nor_node['val'] = remaining
					nor_node.pop('_fp', None)
				else:
					nor_node['val'] = remaining
					nor_node.pop('_fp', None)
			else:
				negated_leaf = first['limit'][negated_idx]
				first['limit_node']['val'] = [c for c in first['limit_node']['val'] if c is not negated_leaf]
			first_cond['key'] = 'else_if'
			first_cond.pop('_fp', None)
			second_cond.pop('_fp', None)
			node_list[i], node_list[j] = node_list[j], node_list[i]
			changed_any = True
			print(f"Reordered if/if into if/else_if (dropped trigger leaf {negated_leaf.get('key', '')})", file=sys.stderr)
			i = j + 1


	# --- 'break = yes' is a stop: the rest of the block becomes the 'not A' side -----------------
	# 'if = { limit = A  body  break = yes } <rest>' runs 'body' and stops the block while A
	# holds, and runs <rest> while it does not - so <rest> really is the else side. Early
	# Stellaris had no 'else_if', so the idiom is everywhere ('on_action_events_1.txt',
	# 'horizonsignal_events.txt'). <rest> takes the cheapest fitting shape:
	#   * a run of 'break' conditionals reaching the block end -> an 'else_if' chain,
	#   * nothing -> the trailing 'break' is simply redundant,
	#   * an 'else' already there -> what follows belongs inside it, and
	#   * otherwise the 'not A' side: an empty body negates the condition
	#     ('if = { limit = { NOT = { A } } <rest> }'), a non-empty body keeps the 'else' form.
	# Effect-side only, and only while the stop is local: inside a 'while' the same 'break' ends
	# the loop, and inside an 'inline_script' the rest of the block belongs to the caller.
	if CONDITIONAL_CONVERSIONS and scope_context in (None, 'effect') and break_is_local:
		i = 0
		while i < len(node_list):
			cond = node_list[i]
			if (cond.get('type') != 'node' or cond.get('op') != '='
					or cond.get('key') not in ('if', 'else_if', 'else')
					or not _ends_with_break_yes(cond)):
				i += 1
				continue
			if scope_context is None and cond.get('key') != 'else' and _if_condition_guesses_trigger(cond):
				i += 1
				continue
			# the run of 'break' conditionals after this one, stepping over comment lines:
			# they stay exactly where they are, which is between the branches of the chain
			# ('distant_stars_events_2.txt'). 'k' lands on the first node that is neither a
			# comment nor a break conditional, so 'rest' still starts at a real node.
			run = []
			k = i + 1
			while k < len(node_list):
				if node_list[k].get('type') == 'comment':
					k += 1
					continue
				if (node_list[k].get('type') == 'node' and node_list[k].get('op') == '='
						and node_list[k].get('key') in ('if', 'else_if')
						and _ends_with_break_yes(node_list[k])):
					run.append(k)
					k += 1
					continue
				break
			rest = node_list[k:]
			if cond.get('key') == 'else':
				# 'else' is the last link of its chain, so its 'break' can only ever stop the
				# block the chain sits in: when the chain is the last thing in that block the
				# 'break' is what the block closing brace already does ('leviathans_events_2.txt'
				# line 4232). Script after the chain is skipped when the else runs, so a 'break'
				# in front of it is doing real work and stays - the other readings above are for
				# a conditional that still has an 'A' to negate, which an 'else' has not.
				if (len([c for c in cond.get('val', []) if c.get('type') != 'comment']) > 1
						and not _holds_script(rest)):
					_remove_trailing_break(cond)
					cond.pop('_fp', None)
					changed_any = True
					print("Removed a trailing 'break = yes' from an else", file=sys.stderr)
				i += 1
				continue
			if run:
				# The branches of a 'break' dispatch: each one stops the block, so only the first
				# matching branch can have any effect and the branches are the links of one chain.
				# Whatever follows the run is what happens when none of them matched - the chain's
				# 'else' - so it moves in there ('leviathans_events_2.txt' style dispatch chains
				# with script behind them, 'precursor_events.txt' artifact sellers). An 'else' the
				# chain already ends in is used, and script behind that goes inside it too.
				_remove_trailing_break(cond)
				cond.pop('_fp', None)
				for m in run:
					_remove_trailing_break(node_list[m])
					node_list[m]['key'] = 'else_if'
					node_list[m].pop('_fp', None)
				tail = node_list[k:]
				if _holds_script(tail):
					if str(tail[0].get('key', '')) == 'else' and isinstance(tail[0].get('val'), list):
						if any(c.get('type') == 'node' for c in tail[1:]):
							print("WARNING: script after the else of a 'break' chain - moving it into the else", file=sys.stderr)
						tail[0]['val'] = list(tail[0]['val']) + list(tail[1:])
						tail[0].pop('_fp', None)
						del node_list[k + 1:]
					else:
						node_list[k:] = [{'key': 'else', 'op': '=', 'val': list(tail), 'type': 'node'}]
				changed_any = True
				print("Turned a 'break' dispatch chain into if/else_if", file=sys.stderr)
				i = k
				continue
			if (k < len(node_list) and node_list[k].get('type') == 'node'
					and str(node_list[k].get('key', '')) == 'else'):
				# The 'else' sits directly behind the conditional (nothing of its own kind in
				# between - the run above is empty here), so the pair already runs one of the two
				# branches and the 'break' adds nothing.
				else_node = node_list[k]
				limit_node = None
				for child in cond.get('val', []):
					if child.get('type') == 'node' and child.get('key') == 'limit':
						limit_node = child
						break
				guard_body = [c for c in cond.get('val', [])
						if c.get('type') == 'node' and c is not limit_node and c.get('key') != 'break']
				if limit_node is not None and not guard_body and isinstance(else_node.get('val'), list):
					# Nothing but the 'break' in the body: that is the guard reading, so invert its
					# limit and take the else's script rather than leave an empty 'if' behind - the
					# same shape the guard without an else gets ('horizonsignal_events.txt'
					# akx.9470). Script behind the else is skipped by that 'break' just as the
					# else's own body is, so it comes along into the inverted if.
					if _holds_script(node_list[k + 1:]):
						print("WARNING: script after the else of a 'break' guard - moving it into the inverted if", file=sys.stderr)
					moved = list(else_node['val']) + list(node_list[k + 1:])
					_attach_comments(cond, else_node)
					# 'break' guard with an empty body: the limit is negated as a whole, and a
					# multi-condition limit is a conjunction, so '_not_node' spells it 'NAND'.
					limit_node['val'] = [_not_node(list(limit_node.get('val', [])))]
					_remove_trailing_break(cond)
					cond['val'] = list(cond.get('val', [])) + moved
					cond.pop('_fp', None)
					del node_list[k:]
					changed_any = True
					print("Inverted the limit of an empty-bodied 'break' guard onto its else", file=sys.stderr)
					i += 1
					continue
				if _holds_script(node_list[k + 1:]):
					print("WARNING: an else after 'break = yes' with script following - moving that script into the else", file=sys.stderr)
					else_node['val'] = list(else_node.get('val', [])) + list(node_list[k + 1:])
					else_node.pop('_fp', None)
					del node_list[k + 1:]
				_remove_trailing_break(cond)
				cond.pop('_fp', None)
				changed_any = True
				print("Removed a redundant 'break = yes' in front of an else", file=sys.stderr)
				i += 1
				continue
			if (k < len(node_list) and node_list[k].get('type') == 'node'
					and str(node_list[k].get('key', '')) == 'else_if'):
				# What follows continues *this* chain, so it must never be wrapped up as if it
				# were unrelated script: its leading 'else_if' would lose the 'if' it belongs to.
				# Nothing after the chain means the 'break' is simply redundant, since a chain
				# already excludes the branches below the one that ran ('crisis_events_2.txt'
				# line 2092). Script after the chain only runs when this branch did not, so the
				# chain moves under an 'else' with its leading 'else_if' rebased to an 'if' -
				# keeping the chain valid and its guards intact.
				chain_end = k
				while (chain_end < len(node_list) and node_list[chain_end].get('type') == 'node'
						and str(node_list[chain_end].get('key', '')) in ('else_if', 'else')):
					chain_end += 1
				if not _holds_script(node_list[chain_end:]):
					_remove_trailing_break(cond)
					cond.pop('_fp', None)
					changed_any = True
					print("Removed a redundant 'break = yes' in front of a chain", file=sys.stderr)
					i += 1
					continue
				moved = list(node_list[k:chain_end]) + list(node_list[chain_end:])
				_remove_trailing_break(cond)
				cond.pop('_fp', None)
				if str(moved[0].get('key', '')) == 'else_if':
					moved[0]['key'] = 'if'
					moved[0].pop('_fp', None)
				node_list[k:] = [{'key': 'else', 'op': '=', 'val': moved, 'type': 'node'}]
				changed_any = True
				print("Moved the chain after 'break = yes' into an else with its else_if rebased", file=sys.stderr)
				i += 1
				continue
			if not _holds_script(rest):
				_remove_trailing_break(cond)
				cond.pop('_fp', None)
				changed_any = True
				print("Removed a redundant trailing 'break = yes'", file=sys.stderr)
				i += 1
				continue
			limit_node = None
			for child in cond.get('val', []):
				if child.get('type') == 'node' and child.get('key') == 'limit':
					limit_node = child
					break
			if limit_node is None:
				i += 1
				continue
			body_nodes = [c for c in cond.get('val', [])
					if c.get('type') == 'node' and c is not limit_node and c.get('key') != 'break']
			if not body_nodes:
				# only the 'break' was there: negate the condition and keep the rest in the body
				limit_node['val'] = [_not_node(list(limit_node.get('val', [])))]
				_remove_trailing_break(cond)
				cond['val'] = list(cond.get('val', [])) + list(rest)
				cond.pop('_fp', None)
				del node_list[k:]
				changed_any = True
				print("Negated a 'break' guard onto the script that follows it", file=sys.stderr)
				i += 1
				continue
			# a non-empty body keeps the else form: 'if A { body } else = { <rest> }'
			_remove_trailing_break(cond)
			cond.pop('_fp', None)
			node_list[k:] = [{'key': 'else', 'op': '=', 'val': list(rest), 'type': 'node'}]
			changed_any = True
			print("Moved the script after 'break = yes' into an else", file=sys.stderr)
			i += 1

	# --- HOIST A CHAIN OUT OF AN 'else' ----------------------------------------------------------
	# 'else = { <comments> if = { … } else_if = { … } else = { … } }' is just the next links of
	# the chain it hangs off, one indentation level deeper: that branch runs exactly when the
	# condition above it failed, which is what 'else_if' means. Hand written files use this
	# shape ('distant_stars_events_2_OLD.txt'); hoisting it makes them come out identical to the
	# 'break = yes' form, which the rule above folds into the same flat chain. Only an 'else'
	# whose whole body is comments plus one complete chain is hoisted - an 'else' with any other
	# script in it stays as it is, since its first branch would then run unconditionally.
	if CONDITIONAL_CONVERSIONS and scope_context in (None, 'effect'):
		for idx in range(len(node_list) - 1, -1, -1):
			else_node = node_list[idx]
			if (else_node.get('type') != 'node' or else_node.get('op') != '='
					or str(else_node.get('key', '')) != 'else'
					or not isinstance(else_node.get('val'), list)):
				continue
			body = else_node['val']
			if _has_raw_block(body):
				# A raw block ('switch') not parsed as a node would fall out of the 'else' and
				# run in every case once the chain is hoisted - 'crisis_events_2.txt' line 2649.
				continue
			links = [c for c in body if c.get('type') == 'node']
			if not links or links[0].get('key') != 'if' or links[0].get('op') != '=':
				continue
			if not all(c.get('key') in ('else_if', 'else') and c.get('op') == '=' for c in links[1:]):
				continue
			if sum(1 for c in links if c.get('key') == 'else') > 1:
				continue
			# the chain takes over the 'else' it was hiding in: its 'if' becomes the 'else_if'
			links[0]['key'] = 'else_if'
			links[0].pop('_fp', None)
			carried = []
			for meta in ('_cm_open', '_cm_inline', '_cm_close'):
				if meta not in else_node:
					continue
				if meta in links[0]:
					# Both the 'else' and the link it was hiding carry a comment here. They are
					# two comments, so they must not be glued onto one line: the link's own one
					# moves to the top of the promoted body, the 'else' one keeps the opener.
					carried.append({'type': 'comment', 'val': str(links[0].pop(meta)).strip()})
				links[0][meta] = else_node[meta]
			if carried and isinstance(links[0].get('val'), list):
				links[0]['val'] = carried + list(links[0]['val'])
			node_list[idx:idx + 1] = body
			changed_any = True
			print("Hoisted an if/else_if chain out of an else", file=sys.stderr)

	# --- OR NEGATION FOLD ---
	# 'OR = { NOT = { exists = X }  X = { NOT = { C.. } } }' says 'not(exists X) OR
	# (X exists AND not C..)', which is exactly 'not(X exists AND C..)' - so the whole OR
	# collapses into 'NOT = { X? = { C.. } }'. Other tools (and hand converted files) use
	# that long form for 'NOT = { X = { C.. } }'. The OR node itself is rewritten (one
	# node in, one node out), so its container is irrelevant: AND/OR/count semantics of
	# the parent are untouched.
	if _ACTIVE_SAFE_NAV in ('fold', 'revert', 'ignore'):
		for node in node_list:
			if node.get('type') != 'node' or str(node.get('key', '')) != 'OR':
				continue
			folded = _or_negation_scope_fold(node)
			if not folded:
				continue
			scope_name = folded['scope']
			block = folded['block']
			inner = folded['inner']
			if _ACTIVE_SAFE_NAV != 'fold' and _is_safe_nav_key(block.get('key')):
				# A '?' block is safe navigation itself: 'revert' unfolds it on its own, and
				# 'ignore' leaves it alone in both directions.
				continue
			if _ACTIVE_SAFE_NAV != 'fold' and not folded.get('negated'):
				# Without safe navigation only the positive-block direction is folded. The other one -
				# a block that already holds the negation - belongs to 'Extracted common scope root
				# from NAND block', which turns the NAND straight back into this very OR
				# (00_rules.txt, the 'overlord' pair), so folding it here would only burn a pass.
				continue
			# Comments can sit anywhere between the two children - keep every one of them.
			moved_comments = [c for c in node.get('val', []) if c.get('type') == 'comment']
			moved_comments += [c for c in folded['guard'].get('val', []) if c.get('type') == 'comment']
			block_comments = [c for c in block.get('val', []) if c.get('type') == 'comment']
			if (_ACTIVE_SAFE_NAV == 'fold' and folded.get('negated')
					and _is_negation_node(folded['negated'])):
				# The content is a negation ('C = yes' -> 'C = no'), so the folded block reads
				# 'NOT = { X? = { C = no } }' - a double negation inside the block. Taken while it
				# stays on one line, and only when the OR wrote its guard first
				# ('NOT = { exists = X }  X = { .. }'): there the pair reads shorter than the OR
				# ('an4_events.txt'), while a block the compactor would spread over several lines
				# keeps its OR - what the specs around 'if = { limit = { exists = federation } .. }'
				# pin. A comment anywhere in the pair takes the one line away as well.
				first_node = next((c for c in node.get('val', []) if c.get('type') == 'node'), None)
				candidate = {'key': 'NOT', 'op': '=', 'type': 'node',
					'val': [{'key': scope_name + '?', 'op': '=', 'type': 'node',
						'val': [folded['negated']]}]}
				if (first_node is not folded['guard'] or moved_comments or block_comments
						or any(block.get(meta) for meta in ('_cm_open', '_cm_inline', '_cm_close'))
						or not should_be_compact(candidate)):
					continue
			# The block content becomes the positive form of its negation: a NOT simply
			# loses its wrapper ('not(X exists and C..)'), 'NOR {C..}' becomes 'OR {C..}',
			# 'leaf = no' becomes 'leaf = yes' - all the same expression. A block that held the
			# expression itself ('revert' writes 'X = { C.. }' for this pair) keeps it and gains
			# the negation the fold needs.
			content = ([folded['negated']] if folded.get('negated')
				else _get_positive_form(inner, guaranteed))
			if not content:
				continue
			for meta in ('_cm_inline', '_cm_open', '_cm_close'):
				if meta in inner and not _carries_comment(content, inner[meta]):
					block[meta] = block.get(meta, '') + inner[meta]
			for meta in ('_cm_inline', '_cm_open', '_cm_close'):
				if meta in folded['guard']:
					node[meta] = node.get(meta, '') + folded['guard'][meta]
				if meta in folded['exists']:
					node[meta] = node.get(meta, '') + folded['exists'][meta]
			block['val'] = block_comments + list(content)
			node['op'] = '='
			if _ACTIVE_SAFE_NAV == 'fold':
				block['key'] = scope_name + '?'
				node['key'] = 'NOT'
				node['val'] = moved_comments + [block]
				print(f"Folded OR negation into safe navigation: {scope_name}?", file=sys.stderr)
			else:
				# No safe navigation: the pair is the guarded NAND it started as - 'not(X exists and
				# C..)' with the guard kept explicit, which is also what the NAND rule below keeps.
				node['key'] = 'NAND'
				node['val'] = [copy.deepcopy(folded['exists'])] + moved_comments + [block]
				print(f"Folded OR negation into a guarded NAND: {scope_name}", file=sys.stderr)
			node.pop('_fp', None)
			changed_any = True

	# --- SAFE NAVIGATION (?=) OPTIMIZATION ---
	# Only collapse guard + scope pairs that are logically ANDed together: an implicit AND list,
	# an AND block, or a container that ANDs its children (and negates the whole - the '?' block
	# keeps the existence inside that conjunction, see '_guard_fold_allowed'). Inside OR/NOR the
	# two nodes are ORed, and 'calc_true_if' counts its entries, so folding them into 'scope?'
	# would turn 'exists OR scope' into 'exists AND scope'.
	if _ACTIVE_SAFE_NAV == 'fold' and _guard_fold_allowed(parent_key):
		i = 0
		while i < len(node_list):
			node = node_list[i]
			guard_key = str(node.get('key', ''))
			guard_scopes = None
			if node['type'] == 'node' and guard_key == 'exists' and node.get('op') == '=':
				guard_scope = str(node.get('val', ''))
				if guard_scope:
					guard_scopes = (guard_scope,)
			elif (node['type'] == 'node' and guard_key == 'has_owner' and node.get('op') == '='
					and str(node.get('val', '')).lower() == 'yes'
					and _guard_fold_allowed(parent_key)):
				# 'has_owner = yes' names no scope, so it may only be folded into a directly
				# following owner-like block (HAS_OWNER_SCOPE_GUARDS) and only where the context
				# is 'guard AND scope', where 'has_owner AND owner = { ... }' really is 'owner?'.
				guard_scopes = HAS_OWNER_SCOPE_GUARDS

			if guard_scopes:
				# A guard may only be dropped when it protects nothing but the scope block:
				# either that block follows directly (comment nodes in between are fine),
				# or the siblings in between never use the scope as a value - e.g.
				# 'exists = from' / 'is_owned_by = from' / 'from = { ... }' keeps its guard,
				# while 'exists = from' / 'has_star_flag = x' / 'from = { ... }' folds.
				sibling_idx = -1
				redundant_idx = -1
				redundant_key = ''
				negated_idx = -1
				negated_name = ''
				negated_node = None
				negated_inner = None
				negated_children = None
				safe_nav_idx = -1
				safe_nav_name = ''
				safe_nav_node = None
				safe_nav_block = None
				nor_leaves_idx = -1
				nor_leaves_data = None
				j = i + 1
				skipped = 0  # at most three plain, positive leaves may sit between the guard and its block
				while j < len(node_list):
					cand = node_list[j]
					if cand['type'] == 'comment':
						j += 1
						continue
					if cand['type'] != 'node':
						break
					is_block = isinstance(cand.get('val'), list)
					cand_key = str(cand.get('key', ''))
					if is_block and cand_key in guard_scopes:
						sibling_idx = j
						break
					if is_block and cand_key.endswith('?') and cand_key[:-1] in guard_scopes:
						# The block already is safe navigation: it carries the existence check
						# itself, so the guard in front of it is redundant
						# ('exists = x' AND 'x? = { ... }' is just 'x? = { ... }').
						redundant_idx = j
						redundant_key = cand_key
						break
					if is_block and cand_key in ('NOT', 'NOR', 'NAND'):
						# 'exists = x' + 'NOT = { x = { C.. } }' means 'x exists AND NOT(C..)',
						# which is exactly 'x? = { NOT = { C.. } }'. Detected here, folded below.
						neg = _negated_scope_block(cand, guard_scopes)
						if neg is not None:
							negated_name, negated_inner, negated_children = neg
							negated_idx = j
							negated_node = cand
							break
					if is_block and cand_key == 'NOR':
						# 'exists = x' + 'NOR = { x = { C }, f1, f2, ... }' is 'x exists AND
						# not(C) AND not(f1) AND not(f2) ...', i.e. 'x? = { not(C) }' plus one
						# 'NOT = { f }' per leaf. Detected here, folded below.
						nor_leaves = _nor_scope_block_with_leaves(cand, guard_scopes)
						if nor_leaves is not None:
							nor_leaves_idx = j
							nor_leaves_data = nor_leaves
							break
					if is_block and cand_key == 'NOT':
						# 'exists = x' + 'NOT = { x? = { C.. } }': the guard and the safe
						# navigation block assert the same thing, so one of them is redundant -
						# 'x exists AND not C..' is simply 'x? = { NOT = { C.. } }'.
						safe = _negated_safe_nav_block(cand, guard_scopes)
						if safe is not None:
							safe_nav_name, safe_nav_block = safe
							safe_nav_idx = j
							safe_nav_node = cand
							break
					# A negation between them stops the fold outright: only plain conditions - leaves or
					# scope blocks - may sit in between. Folding across a NOT/NOR/NAND changes what the
					# guard means, and 'has_owner = yes' / 'NOT = { ... }' / 'space_owner = { ... }' is
					# exactly the shape the NOR grouping then reads as a dead-NOR left-over and
					# rewrites, reordering the script (shroud_events.txt, caravaneer_events.txt).
					if is_block and cand_key in ('NOT', 'NOR', 'NAND'):
						break
					# Anything else lies between the guard and the scope block. Dropping the guard
					# is only allowed when such a sibling cannot touch that scope:
					# 'exists = from' / 'is_owned_by = from' / 'from = { ... }' must stay as is.
					if any(_uses_scope_as_value([cand], name) for name in guard_scopes):
						break
					# A plain positive leaf or a whole trigger block may sit in between: the list is
					# trigger script (a bare 'exists' cannot be anything else), the guard gates no
					# sibling, and the folded 'x? = { ... }' re-asserts the existence itself - so
					# 'exists = x' + 'species = { ... }' + 'x = { ... }' is the same statement as
					# 'species = { ... }' + 'x? = { ... }' (00_rules.txt). A negated leaf ('= no')
					# still stops the scan.
					if cand.get('op') == '=' and cand.get('val') == 'no':
						break
					# Up to three such conditions may sit in between; any further and the guard is
					# no longer clearly nearby, so leave 'exists = x' + 'x = { ... }' as written.
					skipped += 1
					if skipped > 3:
						break
					j += 1

				if redundant_idx != -1:
					cm_inline = node.get('_cm_inline')
					if cm_inline:
						sib = node_list[redundant_idx]
						sib['_cm_open'] = cm_inline + sib.get('_cm_open', '')
					node_list.pop(i)
					changed_any = True
					print(f"Removed redundant guard before safe navigation: {redundant_key}", file=sys.stderr)
					continue

				if negated_idx != -1:
					inner_nodes = [c for c in negated_children if c.get('type') == 'node']
					if inner_nodes:
						if len(inner_nodes) == 1:
							neg_node = {'key': 'NOT', 'op': '=', 'val': negated_children, 'type': 'node'}
						else:
							neg_node = {'key': 'NAND', 'op': '=', 'val': negated_children, 'type': 'node'}
						for meta in ('_cm_inline', '_cm_open', '_cm_close'):
							if meta in negated_inner:
								neg_node[meta] = negated_inner[meta]
						# Reuse the NOT/NOR/NAND node as the 'xyz?' node, so the siblings
						# between the guard and the block keep their exact place.
						negated_node['key'] = negated_name + '?'
						negated_node['val'] = [neg_node]
						cm_inline = node.get('_cm_inline')
						if cm_inline:
							negated_node['_cm_open'] = cm_inline + negated_node.get('_cm_open', '')
						node_list.pop(i)
						changed_any = True
						print(f"Applied safe navigation (negated scope): {negated_name}?", file=sys.stderr)
						continue

				if nor_leaves_idx != -1:
					scope_name, scope_block, scope_children, other_leaves = nor_leaves_data
					nor_node = node_list[nor_leaves_idx]
					orig_val = nor_node.get('val', [])
					inner_nodes = [c for c in scope_children if c.get('type') == 'node']
					neg_node = {'key': 'NOT' if len(inner_nodes) == 1 else 'NAND', 'op': '=', 'val': scope_children, 'type': 'node'}
					for meta in ('_cm_inline', '_cm_open', '_cm_close'):
						if meta in scope_block:
							neg_node[meta] = scope_block[meta]
					for meta in ('_cm_inline', '_cm_open', '_cm_close'):
						if meta in nor_node:
							neg_node[meta] = nor_node.pop(meta) + neg_node.get(meta, '')
					nor_node['key'] = scope_name + '?'
					nor_node['op'] = '='
					nor_node['val'] = [neg_node]
					cm_inline = node.get('_cm_inline')
					if cm_inline:
						nor_node['_cm_open'] = cm_inline + nor_node.get('_cm_open', '')
					# Keep the NOR's other children in place: comments stay, each leaf becomes
					# its own 'NOT = { leaf }'.
					replacement = [nor_node]
					for item in orig_val:
						if item is scope_block:
							continue
						if item.get('type') == 'comment':
							replacement.append(item)
						else:
							replacement.append({'key': 'NOT', 'op': '=', 'val': [copy.deepcopy(item)], 'type': 'node'})
					node_list[nor_leaves_idx:nor_leaves_idx + 1] = replacement
					node_list.pop(i)
					changed_any = True
					print(f"Folded NOR scope with leaves into safe navigation: {scope_name}?", file=sys.stderr)
					continue

				if safe_nav_idx != -1:
					# Reuse the NOT node as the 'x?' node, so the siblings between the guard
					# and the block keep their position. Its inner NOT moves one level in.
					outer_not = _not_node(safe_nav_block.get('val', []))
					for meta in ('_cm_inline', '_cm_open', '_cm_close'):
						if meta in safe_nav_block:
							outer_not[meta] = safe_nav_block.pop(meta)
					safe_nav_node['key'] = safe_nav_name + '?'
					safe_nav_node['val'] = [outer_not]
					cm_inline = node.get('_cm_inline')
					if cm_inline:
						safe_nav_node['_cm_open'] = cm_inline + safe_nav_node.get('_cm_open', '')
					node_list.pop(i)
					changed_any = True
					print(f"Merged redundant guard into safe navigation: {safe_nav_name}?", file=sys.stderr)
					continue

				if sibling_idx != -1:
					sibling = node_list[sibling_idx]
					scope_name = str(sibling.get('key', ''))
					# Found a match!
					sibling['key'] = scope_name + '?'

					# The guard's inline comment moves onto the scope block's opening brace
					cm_inline = node.get('_cm_inline')
					if cm_inline:
						sibling['_cm_open'] = cm_inline + sibling.get('_cm_open', '')

					# Remove the guard node
					node_list.pop(i)
					changed_any = True
					print(f"Applied safe navigation: {scope_name}?", file=sys.stderr)
					# i does not increment since we removed an item at i.
					# The next element now sits at i, so re-check it.
					continue
			elif node['type'] == 'node' and node.get('key') == 'if' and node.get('op') == '=':
				if_children = node.get('val')
				if scope_context == 'trigger':
					# In trigger scope 'if = { limit = L body }' means 'L implies body', which
					# 'scope? = { body }' (exists AND body) does not express. So never fold such
					# conditionals; leave them exactly as they are. (Inside 'allow' blocks they
					# were already rewritten as an OR implication above.)
					i += 1
					continue
				if scope_context is None:
					# Unknown container (a scripted effect, a rule, ...): only a body that proves
					# effect script may be read as 'exists AND body'. Trigger evidence leaves the
					# conditional to the OR rule above, and a body that proves nothing is left
					# exactly as written - the absence of trigger evidence is not proof of effect.
					# This used to fold whenever the body was merely not provably trigger, which
					# turned rule conditionals ('if = { limit = { exists = from } from = {
					# uses_fauna_ship_sizes = yes } }') into 'from? = { ... }' - 00_rules.txt.
					body_nodes = []
					if isinstance(if_children, list):
						body_nodes = [c for c in if_children
							if c.get('type') == 'node' and c.get('key') != 'limit']
					if _body_scan_hint(body_nodes) != 'effect':
						i += 1
						continue
				if isinstance(if_children, list):
					# Find the limit block
					limit_node = None
					limit_idx = -1
					for idx, child in enumerate(if_children):
						if child['type'] == 'node' and child.get('key') == 'limit' and child.get('op') == '=' and isinstance(child.get('val'), list):
							limit_node = child
							limit_idx = idx
							break

					if limit_node:
						# Find all exists checks in the limit block
						exists_node = []
						for idx, child in enumerate(limit_node['val']):
							if child['type'] == 'node':
								if child.get('key') == 'exists' and child.get('op') == '=':
									target_name = str(child.get('val', ''))
									if target_name:
										exists_node = [(child, idx, target_name)]
								break # Only 1 child

						# For each exists check, look for a sibling outside limit in if_children
						optimized_any_for_this_if = False
						for exists_node, exists_idx, target_name in exists_node:
							sibling_node = None
							sibling_idx = -1
							for idx, child in enumerate(if_children):
								if idx != limit_idx and child['type'] == 'node' and str(child.get('key', '')) == target_name:
									sibling_node = child
									sibling_idx = idx
									break

							if sibling_node:
								# Found a match!
								# Determine if we can do full collapse or partial simplification
								other_limit_conditions = [
									c for c in limit_node['val']
									if c['type'] == 'node' and (c.get('key') != 'exists' or str(c.get('val', '')) != target_name)
								]
								other_if_actions = [
									c for idx, c in enumerate(if_children)
									if c['type'] == 'node' and idx != limit_idx and idx != sibling_idx
								]

								if not other_if_actions and not other_limit_conditions:
									# Check for ELSE/ELSE_IF following this IF in the parent list
									has_else_following = False
									for next_idx in range(i + 1, len(node_list)):
										next_node = node_list[next_idx]
										if next_node['type'] == 'comment':
											continue
										if next_node.get('key') in ('else', 'else_if'):
											has_else_following = True
										break

									if not has_else_following:
										# Case A: Complete collapse
										sibling_node['key'] = target_name + '?'

										# Every comment of the nodes that disappear - the guard, the 'limit'
										# and the 'if' itself - lands on the folded block. The opening ones
										# share one line, in the order they were written:
										# 'fromfrom? = { # note one # limit brace # if brace'; a comment
										# after one of the closing braces stays trailing.
										carried = exists_node.get('_cm_inline') or ''
										for source in (limit_node, node):
											for meta in ('_cm_open', '_cm_inline'):
												carried += source.get(meta) or ''
										if carried and not _carries_comment([sibling_node], carried):
											sibling_node['_cm_open'] = carried + sibling_node.get('_cm_open', '')
										for source in (limit_node, node):
											close = source.get('_cm_close')
											if close and not _carries_comment([sibling_node], close):
												sibling_node['_cm_close'] = sibling_node.get('_cm_close', '') + close

										# Collect comments from limit node and if children
										comments_to_keep = []
										for c in limit_node['val']:
											if c['type'] == 'comment':
												comments_to_keep.append(c)
										for c in if_children:
											if c['type'] == 'comment':
												comments_to_keep.append(c)

										nodes_to_insert = comments_to_keep + [sibling_node]
										node_list[i:i+1] = nodes_to_insert
										changed_any = True
										optimized_any_for_this_if = True
										print(f"Collapsed if-exists check for target: {target_name}?", file=sys.stderr)
										break # break exists_node loop since we replaced the whole 'if' node
									# else: # DEBUG # Cannot collapse — ELSE/ELSE_IF would break
									# 	print(f"Skipped if-exists collapse for {target_name}: ELSE/ELSE_IF follows", file=sys.stderr)

						if optimized_any_for_this_if:
							continue
			i += 1

	# --- SAFE NAVIGATION REVERT (? -> exists) ---
	elif _ACTIVE_SAFE_NAV == 'revert':
		i = 0
		while i < len(node_list):
			node = node_list[i]
			node_key = str(node.get('key', ''))
			if node['type'] == 'node' and node_key.endswith('?') and isinstance(node.get('val'), list):
				target_name = node_key[:-1]
				if not target_name:
					i += 1; continue

				# 'scope? = { ... }' is 4.4+ syntax. The 'if = { limit = { exists = scope } ... }'
				# wrapper is only emitted when we are sure we are in an effect scope; everywhere else
				# (trigger scope, scopes nested in a trigger block such as 'trigger = { from = { ... } }',
				# and unknown/custom scopes) revert to the flat 'exists = scope' + 'scope = { ... }' pair,
				# because a conditional in a trigger means 'implied by the limit', not 'and'.
				if scope_context == 'effect':
					is_trigger_context = False
				elif scope_context == 'trigger':
					is_trigger_context = True
				else:
					# Unknown container: the block's own leaves decide - an effect verb means the IF wrapper.
					is_trigger_context = _body_scan_hint(node.get('val', [])) != 'effect'
				exists_node = {'key': 'exists', 'op': '=', 'val': target_name, 'type': 'node'}
				scope_node = {k: v for k, v in node.items() if k not in ('_fp',)}
				# A comment on the '?' brace describes the existence guard that the unfold creates,
				# so it moves onto the 'exists = scope' line it becomes:
				# 'scope? = { # why ...' -> 'exists = scope # why' + 'scope = { ...'.
				brace_comment = scope_node.pop('_cm_open', None)
				if brace_comment:
					exists_node['_cm_inline'] = brace_comment
				# The parser stores leading comments twice (standalone comment nodes AND
				# '_cm_preceding' on the next node). Splitting one node into two would carry
				# that copy along and re-materialize it later -> duplicated comment.
				cm_preceding = node.get('_cm_preceding')
				if cm_preceding:
					j = i - 1
					found = 0
					while j >= 0 and node_list[j].get('type') == 'comment':
						j -= 1
						found += 1
					if found >= len(cm_preceding):
						scope_node.pop('_cm_preceding', None)
				scope_node['key'] = target_name

				if is_trigger_context:
					# Trigger context: simple exists + scope form
					# Preserve inline comment on the scope node
					cm_inline = node.pop('_cm_inline', None)
					if cm_inline:
						scope_node['_cm_inline'] = cm_inline

					if parent_key in GUARD_INHERIT_BLOCKED:
						and_node = {'key': 'AND', 'op': '=', 'val': [exists_node, scope_node], 'type': 'node'}
						node_list[i:i+1] = [and_node]
					else:
						# In a conjunctive list an identical guard directly in front already covers
						# this node - do not write 'exists = x' twice.
						prev_idx = i - 1
						while prev_idx >= 0 and node_list[prev_idx].get('type') == 'comment':
							prev_idx -= 1
						prev_is_same_guard = (prev_idx >= 0
							and node_list[prev_idx].get('type') == 'node'
							and node_list[prev_idx].get('key') == 'exists'
							and str(node_list[prev_idx].get('val', '')) == target_name)
						if prev_is_same_guard:
							# The unfold does not write a new guard: the comment goes above the one
							# that is already there, so it is not dropped with 'exists_node' and not
							# glued onto that guard's own inline comment either.
							if brace_comment:
								node_list.insert(prev_idx, {'type': 'comment', 'val': brace_comment.strip()})
								i += 1 # everything from prev_idx on has moved one slot down
							node_list[i:i+1] = [scope_node]
						else:
							node_list[i:i+1] = [exists_node, scope_node]

					changed_any = True
					print(f"Reverted safe navigation (trigger): {target_name}", file=sys.stderr)
				else:
					# Non-trigger context: wrap in IF block
					limit_node = {'key': 'limit', 'op': '=', 'val': [exists_node], 'type': 'node'}
					# Preserve inline comment from original node on the scope node
					cm_inline = scope_node.pop('_cm_inline', None)
					if cm_inline:
						limit_node['_cm_inline'] = cm_inline

					if_node = {'key': 'if', 'op': '=', 'val': [limit_node, scope_node], 'type': 'node'}

					node_list[i:i+1] = [if_node]

					changed_any = True
					print(f"Reverted safe navigation (effect): {target_name} -> IF block", file=sys.stderr)
				continue
			i += 1

	new_list = []
	for node in node_list:
		if node['type'] == 'comment': new_list.append(node); continue
		key = node.get('key', '')
		if isinstance(node.get('val'), list):
			# New Normalization Rule: convert < 1 to = 0 for non-negative blocks
			if key.startswith(('count_', 'num_')):
				for child in node['val']:
					if child['type'] == 'node' and child.get('key') in ('value', 'count'):
						child_op = child.get('op')
						child_val = str(child.get('val', ''))
						if child_op == '<' and child_val == '1':
							child['op'] = '='
							child['val'] = '0'
							changed_any = True
							print(f"Normalized {key} < 1 to = 0", file=sys.stderr)
						elif child_op == '<=' and child_val == '0':
							child['op'] = '='
							child['val'] = '0'
							changed_any = True
							print(f"Normalized {key} <= 0 to = 0", file=sys.stderr)
						elif child_op == '!=' and child_val == '0':
							child['op'] = '>'
							changed_any = True
							print(f"Normalized {key} != 0 to > 0", file=sys.stderr)

			if key in RAW_BLOCKS:
				optimized_children = node['val']
				child_changed = False
				continue
			else:
				child_context = _scope_context_for_key(key, scope_context)
				# A 'break' stops the block its conditional sits in and unwinds through the scope
				# blocks and transparent containers around it, so the rewrites may only treat the
				# following script as the else side while every container on the way up to a fresh
				# effect execution ends with this node - otherwise the 'break' reaches further than
				# the list being rewritten ('marauder_events.txt' line 9675). A 'while' or an
				# 'inline_script' captures it instead, so the flag is cleared outright there.
				child_break_local = (
					str(key) not in BREAK_CAPTURE_KEYS
					and (str(key) in EFFECT_ROOTS
						or (break_is_local and _is_last_script(node_list, node))))
				optimized_children, child_changed = optimize_node_list(node['val'], parent_key=key, level=level+1, scope_context=child_context, guaranteed_scopes=guaranteed, if_implication_context=in_if_implication, break_is_local=child_break_local)
			if child_changed:
				node['val'] = optimized_children; changed_any = True

			key = node.get('key', '') # get fresh key
			if key.startswith('any_'):
				children = node.get('val', [])
				count_comparison_node = None
				for child in children:
					if child.get('type') == 'node' and child.get('key') == 'count' and child.get('op') in ('<', '>', '<=', '>=', '=', '!='):
						count_comparison_node = child
						break
				if count_comparison_node:
					# This is an any_ node with a count condition. This is invalid syntax.
					# Convert to a count_ node. The optimizer will then handle it (e.g. convert back to any_ if count > 0)
					count_key = 'count_' + key[4:]
					node['key'] = count_key
					if WITH_VFIX:
						# Mark the invalid shape this repaired, after any comment it already carries.
						node['_cm_open'] = node.get('_cm_open', '') + ' # Vfix'
					changed_any = True
					print(f"Fixed invalid {key} with count condition to {count_key}", file=sys.stderr)
					key = count_key # update key for following logic

				elif USE_COUNT_TRIGGERS and not USE_ANY_TRIGGERS and isinstance(children, list) and key not in NON_COUNT_TRIGGERS:
					# Convert any_ to count_
					count_key = 'count_' + key[4:]
					limit_node = {'key': 'limit', 'op': '=', 'val': children, 'type': 'node'}
					count_node = {'key': 'count', 'op': '>=', 'val': '1', 'type': 'node'}

					node['key'] = count_key
					node['val'] = [count_node, limit_node]
					changed_any = True
					print(f"Converted {key} to {count_key}", file=sys.stderr)
					key = count_key

			elif key.startswith('count_'):
				children = node.get('val', [])
				children_nodes = [n for n in children if n['type'] == 'node']

				# 1. Try to convert to any_ if enabled
				if USE_ANY_TRIGGERS and not USE_COUNT_TRIGGERS and key not in NON_ANY_TRIGGERS:
					count_comparison_node = None
					is_negative_check = False
					for child in children_nodes:
						if child.get('key') == 'count':
							op = child.get('op')
							val = child.get('val')
							# Positive Checks (Existing): count > 0, count >= 1, count != 0
							if (op in ('>', '!=') and val == '0') or (op == '>=' and val == '1'):
								count_comparison_node = child
								break
							# Negative Checks (New): count < 1, count <= 0, count = 0
							elif (op == '<' and val == '1') or (op == '<=' and val == '0') or (op == '=' and val == '0'):
								count_comparison_node = child
								is_negative_check = True
								break

					if count_comparison_node:
						limit_node = None
						for child in children_nodes:
							if child.get('key') == 'limit' and isinstance(child.get('val'), list):
								limit_node = child
								break

						other_children = [c for c in children_nodes if c not in [count_comparison_node, limit_node]]
						# The 'limit' may be missing ('count_X = { count > 0 }'): that is the plain 'at least one',
						# which is the empty iterator 'any_X = { }' - vanilla never writes one, so the conversion
						# is off unless '--any-triggers' asks for it. A count block with anything else beside the
						# comparison (an 'amount', a second condition) has no 'any_' spelling and stays.
						if not other_children:
							any_key = 'any_' + key[6:]
							comments_from_count_block = [c for c in children if c['type'] == 'comment']
							limit_val = limit_node.get('val') if limit_node else []

							if is_negative_check:
								# Convert to NOT = { any_... = { ... } }
								any_node = {'key': any_key, 'op': '=', 'val': comments_from_count_block + limit_val, 'type': 'node'}

								node['key'] = 'NOT'
								node['op'] = '='
								node['val'] = [any_node]

								# Preserve comments from the original count node
								if node.get('_cm_open'): any_node['_cm_open'] = node['_cm_open']
								if node.get('_cm_close'): any_node['_cm_close'] = node['_cm_close']
								if node.get('_cm_inline'): any_node['_cm_inline'] = node['_cm_inline']
								if node.get('_cm_preceding'): any_node['_cm_preceding'] = node['_cm_preceding']

								# Clear comments on the new wrapper NOT node as they are moved to the inner ANY node,
								# except maybe preceding ones? Usually wrapper takes the place of the old node.
								if '_cm_open' in node: del node['_cm_open']
								if '_cm_close' in node: del node['_cm_close']
								if '_cm_inline' in node: del node['_cm_inline']
								# _cm_preceding stays with the wrapper (node)

								changed_any = True
								print(f"Converted {key} (negative) to NOT = {{ {any_key} }}", file=sys.stderr)
								# Key changed to NOT, so logic stops here for this node
								# continue - DO NOT CONTINUE, allow append!
							else:
								# Positive check (Existing Logic)
								node['key'] = any_key
								node['op'] = '='
								node['val'] = comments_from_count_block + limit_val

								changed_any = True
								print(f"Converted {key} to {any_key}", file=sys.stderr)
								key = any_key # update key for following logic

				# 2. Ensure order of count vs limit if still count_
				if key.startswith('count_') and isinstance(node.get('val'), list):
					current_children = node['val']
					count_idx = -1
					limit_idx = -1
					for idx, child in enumerate(current_children):
						if child['type'] == 'node':
							if child.get('key') == 'count':
								count_idx = idx
							elif child.get('key') == 'limit':
								limit_idx = idx

					if count_idx != -1 and limit_idx != -1 and count_idx > limit_idx:
						count_node = current_children.pop(count_idx)
						current_children.insert(limit_idx, count_node)
						changed_any = True

			## Merge sibling nodes with the same key inside OR/NOR blocks
			elif key in ('OR', 'NOR'):
				# Step 1: Identify mergeable groups and create merged nodes
				merge_candidates = defaultdict(list) # key: [nodes to merge]
				for child in node['val']:
					if child['type'] == 'node' and child.get('key') and isinstance(child.get('val'), list):
						merge_candidates[child.get('key')].append(child)

				final_merged_nodes_by_id = {} # Map original node id to the new merged node, for unique insertion
				nodes_to_skip_ids = set() # Store ids of nodes that have been absorbed into a merged_node

				for k, group in merge_candidates.items():
					if len(group) > 1 and SCOPES_RE.match(k):
						merged_or_children_inner = []

						# Find and skip comment nodes between group members, they will be handled via _cm_preceding
						node_indices_in_group = sorted([i for i, child in enumerate(node['val']) if id(child) in map(id, group)])

						# Comments sitting in front of the first member are skipped out of the rebuilt list,
						# so they have to be put back at the top of the merged block - skipping them
						# without re-emitting them is how a comment disappeared here.
						leading_comment_nodes = []
						if node_indices_in_group:
							first_idx = node_indices_in_group[0]
							back_idx = first_idx - 1
							while back_idx >= 0 and node['val'][back_idx]['type'] == 'comment':
								nodes_to_skip_ids.add(id(node['val'][back_idx]))
								leading_comment_nodes.insert(0, node['val'][back_idx])
								back_idx -= 1

						# Create a map of index to comments preceding it (that are being skipped)
						skipped_comments_by_index = defaultdict(list)
						for i in range(len(node_indices_in_group) - 1):
							start = node_indices_in_group[i]
							end = node_indices_in_group[i+1]
							# Only the run of comments directly in front of the member belongs to it.
							# A comment further back sits behind another statement, and that
							# statement's own group claims it - with two interleaved groups
							# ('root = {..}' and 'owner = {..}' arms of one OR) both used to take it
							# and printed it twice ('00_rules.txt', branch offices in subsidiaries).
							claimed = []
							j = end - 1
							while j > start and node['val'][j]['type'] == 'comment':
								claimed.append(node['val'][j]['val'])
								nodes_to_skip_ids.add(id(node['val'][j]))
								j -= 1
							for c_val in reversed(claimed):
								skipped_comments_by_index[end].append(c_val)

						first_child_id_in_group = id(group[0])

						for idx, g_child in enumerate(group):
							nodes_to_skip_ids.add(id(g_child))

							# Add preceding comments as comment nodes inside the new block
							# ONLY for the first node, as subsequent nodes' comments are caught by skipped_comments_by_index
							if idx == 0 and g_child.get('_cm_preceding'):
								# Those very lines are also comment nodes in front of the member (the
								# parser keeps both copies) and 'leading_comment_nodes' re-emits them
								# at the top of the merged block, so only texts that are not there yet
								# are added - adding both printed the comment twice ('00_rules.txt':
								# '# Not valid if you aren\'t a subject.', above a corporate overlord
								# check).
								covered = {' '.join(str(c.get('val', '')).split()) for c in leading_comment_nodes}
								for c_text in g_child.get('_cm_preceding'):
									if ' '.join(str(c_text).split()) in covered:
										continue
									merged_or_children_inner.append({'type': 'comment', 'val': c_text})

							# Add skipped separate comment nodes (unless it's the first node, whose comments stay outside or handled by _cm_preceding)
							original_index = -1
							# Find the original index of this child
							for i, child in enumerate(node['val']):
								if id(child) == id(g_child):
									original_index = i
									break

							if original_index in skipped_comments_by_index:
								for c_val in skipped_comments_by_index[original_index]:
									merged_or_children_inner.append({'type': 'comment', 'val': c_val})

							is_inner_or = len(g_child['val']) == 1 and g_child['val'][0].get('key') == 'OR'
							if is_inner_or:
								merged_or_children_inner.extend(g_child['val'][0]['val'])
							else:
								children_nodes = [c for c in g_child['val'] if c['type'] == 'node']
								if len(children_nodes) > 1:
									and_block = {'key': 'AND', 'op': '=', 'val': g_child['val'], 'type': 'node'}
									merged_or_children_inner.append(and_block)
								else:
									merged_or_children_inner.extend(g_child['val'])

							if g_child.get('_cm_close'):
								merged_or_children_inner.append({'type': 'comment', 'val': g_child['_cm_close'].strip()})

						# The skipped leading comments come first, in their original order.
						merged_or_children_inner = leading_comment_nodes + merged_or_children_inner
						new_or_block = {'key': 'OR', 'op': '=', 'val': merged_or_children_inner, 'type': 'node'}
						final_merged_node = {'key': k, 'op': '=', 'val': [new_or_block], 'type': 'node'}

						# We intentionally do NOT move _cm_preceding to final_merged_node here,
						# because we moved it INSIDE the block above.

						final_merged_nodes_by_id[first_child_id_in_group] = final_merged_node
						changed_any = True

				# Step 2: Rebuild node['val'] respecting original order and inserting merged nodes
				new_children_list = []
				for child in node['val']:
					if id(child) in final_merged_nodes_by_id:
						# This child is the *first* node of a merged group. Insert the merged node here.
						new_children_list.append(final_merged_nodes_by_id[id(child)])
					elif id(child) in nodes_to_skip_ids:
						# This node was part of a merged group, but not the first one. Skip it.
						continue
					else:
						# This is a normal comment or a node that wasn't merged.
						new_children_list.append(child)

				if changed_any:
					node['val'] = new_children_list

			if key == 'AND':
				unique_nodes = []
				new_children_list = []
				seen_fps = set()  # fingerprint-based fast dedup
				original_children_count = len(node['val'])

				for child in node['val']:
					if child['type'] == 'comment':
						new_children_list.append(child)
						continue

					fp = _node_fingerprint(child)
					if fp in seen_fps:
						continue
					# Verify no collision: check against existing unique nodes
					is_duplicate = any(nodes_are_equal(child, unique_node) for unique_node in unique_nodes)

					if not is_duplicate:
						new_children_list.append(child)
						unique_nodes.append(child)
						seen_fps.add(fp)

				if len(new_children_list) < original_children_count:
					node['val'] = new_children_list
					changed_any = True
					print("Removed duplicate children from AND block", file=sys.stderr)

				children_nodes = [n for n in node['val'] if n['type'] == 'node']
				# NOR <=> AND = { 'NO'/'NOT' ... }
				if children_nodes and all(_is_negation_node(c) or (c.get('key') not in ('limit', 'trigger') and _negate_numerical_comparison_recursively(c, dry_run=True, guaranteed_scopes=guaranteed)) for c in children_nodes) and any(c.get('key') in NEGATION_LOGIC_KEYS or c.get('val') == 'no' for c in children_nodes):
					# User preference: All negative boolean should be merged into NOR, but avoid double negation ('yes' becoming 'no' inside).
					# Only block 'yes' booleans.
					if all(c.get('val') != 'yes' for c in children_nodes):
						new_children = []
						for child in children_nodes:
							new_children.extend(_get_positive_form(child, guaranteed))
						node['key'] = 'NOR'
						node['val'] = new_children
						changed_any = True
						print("Created NOR from AND-NO/NOT structure", file=sys.stderr)
						key = 'NOR'

			if key in ('AND', 'OR', 'NAND', 'NOR'):
				children_nodes = [n for n in node['val'] if n['type'] == 'node']
				if len(children_nodes) > 1:
					first_key = children_nodes[0].get('key', '')
					first_op = children_nodes[0].get('op', '=')
					if first_key and SCOPES_RE.match(first_key):
						# Hoisting a common scope out of AND/OR is 'exists AND ...' either way.
						# In a NAND/NOR the negation applies to each child, so it is only the same
						# expression while the scope exists:
						#   not(X exists and a) and not(X exists and b)  !=  X exists and not(a or b)
						if (all(c.get('key') == first_key and c.get('op') == first_op and isinstance(c.get('val'), list) for c in children_nodes)
								and (key in ('AND', 'OR') or _scope_is_guaranteed(first_key, guaranteed))):
							new_logic_children = []
							for child in node['val']:
								if child['type'] == 'comment':
									new_logic_children.append(child)
								else:
									cm_open = child.get('_cm_open')
									if cm_open:
										new_logic_children.append({'type': 'comment', 'val': cm_open.strip()})
									new_logic_children.extend(child['val'])
									cm_close = child.get('_cm_close')
									if cm_close:
										new_logic_children.append({'type': 'comment', 'val': cm_close.strip()})

							new_val = [
								{
									'key': key,
									'op': node.get('op', '='),
									'val': new_logic_children,
									'type': 'node'
								}
							]

							node['key'] = first_key
							node['op'] = first_op
							node['val'] = new_val
							changed_any = True
							print(f"Extracted common scope {first_key} from {key} block", file=sys.stderr)
							key = first_key

			if key in ('AND', 'OR', 'this'):
				# The AND/OR is redundant. Replace it with its children, preserving comments.
				spliced = _split_single_item_logic(node)
				if spliced is not None:
					new_list.extend(spliced)
					changed_any = True
					print("Simplified AND and OR with single item", file=sys.stderr)
					continue # Important: skip appending the original 'node'

			if key == 'NOR':
				children_nodes = [n for n in node['val'] if n['type'] == 'node']
				# Check for single child optimization
				if len(children_nodes) == 1:
					node['key'] = 'NOT'
					changed_any = True
					key = 'NOT'

				# --- NOR EXTRACTION (De Morgan Expansion) ---
				# User preference: "move no boolean out of 'NOR' blocks"
				# Extract children from NOR if they are 'no' booleans or NOT blocks (double negations). # not negatable numerical comparisons
				elif parent_key not in EXPLICIT_LOGIC_KEYS:
					has_is_same_value = _has_keys_deep(node['val'], {'is_same_value', 'is_same_empire', 'habitability'})

					if has_is_same_value:
						# ORDER-PRESERVING LOGIC (prevents short-circuit evaluation bugs when scope checks are involved)
						should_extract_any = False
						for item in node['val']:
							if item['type'] == 'comment': continue
							if item.get('val') == 'no': should_extract_any = True; break
							elif item.get('key') == 'NOT' and isinstance(item.get('val'), list): should_extract_any = True; break
							# elif _negate_numerical_comparison_recursively(item, dry_run=True): should_extract_any = True; break

						if should_extract_any:
							changed_any = True
							print("Extracted items from NOR preserving order", file=sys.stderr)

							current_nor_group = []
							def flush_nor_group(group_to_flush):
								if not group_to_flush: return
								remaining_nodes = [n for n in group_to_flush if n['type'] == 'node']
								if not remaining_nodes:
									new_list.extend(group_to_flush)
								elif len(remaining_nodes) == 1:
									new_list.append({'key': 'NOT', 'op': '=', 'val': group_to_flush, 'type': 'node'})
								else:
									new_list.append({'key': 'NOR', 'op': '=', 'val': group_to_flush, 'type': 'node'})

							for item in node['val']:
								if item['type'] == 'comment':
									current_nor_group.append(item)
									continue

								should_extract = False
								if item.get('val') == 'no': should_extract = True
								elif item.get('key') == 'NOT' and isinstance(item.get('val'), list): should_extract = True
								# elif _negate_numerical_comparison_recursively(item, dry_run=True): should_extract = True

								if should_extract:
									flush_nor_group(current_nor_group)
									current_nor_group = []

									child_copy = copy.deepcopy(item)
									if item.get('key') == 'NOT':
										extracted_items = [c for c in item['val'] if c['type'] == 'node']
										new_list.extend(extracted_items)
									else:
										child_copy['val'] = 'yes' # _negate_numerical_comparison_recursively(child_copy)
										new_list.append(child_copy)
								else:
									current_nor_group.append(item)

							flush_nor_group(current_nor_group)
							continue # Skip appending original node
					else:
						# BUCKETING LOGIC (groups everything neatly, default behavior for cleaner code)
						nodes_to_extract = []
						remaining_children = []
						for item in node['val']:
							if item['type'] == 'comment':
								remaining_children.append(item)
								continue

							should_extract = False
							if item.get('val') == 'no':
								should_extract = True
							elif item.get('key') == 'NOT' and isinstance(item.get('val'), list):
								should_extract = True
							# elif _negate_numerical_comparison_recursively(item, dry_run=True): should_extract = True

							if should_extract:
								child_copy = copy.deepcopy(item)
								if item.get('key') == 'NOT':
									extracted_items = [c for c in item['val'] if c['type'] == 'node']
									nodes_to_extract.extend(extracted_items)
								else:
									child_copy['val'] = 'yes' # _negate_numerical_comparison_recursively(child_copy)
									nodes_to_extract.append(child_copy)
							else:
								remaining_children.append(item)

						if nodes_to_extract:
							new_list.extend(nodes_to_extract)
							changed_any = True
							print("Extracted double negations from NOR (bucketing)", file=sys.stderr)

							remaining_nodes = [n for n in remaining_children if n['type'] == 'node']
							if not remaining_nodes:
								comments_only = [c for c in remaining_children if c['type'] == 'comment']
								new_list.extend(comments_only)
								continue
							else:
								if len(remaining_nodes) == 1:
									node['key'] = 'NOT'
								node['val'] = remaining_children
								# Continue to append modified node
				elif parent_key in EXPLICIT_LOGIC_KEYS:
					# 'NOR = { NOT = { A }  B  C }' is 'A and not B and not C': the negation inside the
					# NOR cancels. In an ANDed list the terms are hoisted out beside the NOR (the
					# branches above); a list that ORs its children - or negates them all, as this
					# branch's parent does - cannot take them: 'A' next to 'NOR = { B C }' there
					# would be read 'A or not(B or C)'. The AND is written around the NOR instead,
					# 'AND = { A  NOR = { B C } }' (the shape the count_ -> any_ rewrite leaves when
					# it turns a 'count = 0' inside a NOR of an OR into 'NOT = { any_.. = { } }').
					extracted, rest = [], []
					for item in node['val']:
						if item['type'] == 'comment':
							rest.append(item)
						elif item.get('val') == 'no':
							flipped = copy.deepcopy(item)
							flipped['val'] = 'yes'
							extracted.append(flipped)
						elif item.get('key') == 'NOT' and isinstance(item.get('val'), list):
							positive = copy.deepcopy(_get_positive_form(item))
							if positive:
								_attach_comments(positive[0], item)
								extracted.extend(positive)
							else:
								rest.append(item)
						else:
							rest.append(item)
					if extracted:
						rest_nodes = [n for n in rest if n['type'] == 'node']
						new_val = list(extracted)
						if rest_nodes:
							new_val.append({'key': 'NOR' if len(rest_nodes) > 1 else 'NOT',
								'op': '=', 'val': rest, 'type': 'node'})
						node['key'] = 'AND'
						node['op'] = '='
						node['val'] = new_val
						changed_any = True
						key = 'AND'
						print("Cancelled a NOT inside a NOR into an AND", file=sys.stderr)

				# Check for common factors in AND children (De Morgan's Laws extraction)
				# NOR = { AND={A B} AND={A C} }  ->  (NOT={A}) OR (NOR={ AND={B} AND={C} })
				# Logic: !( (A&B) | (A&C) ) = !( A & (B|C) ) = !A | !(B|C)
				elif len(children_nodes) > 1 and all(child.get('key') == 'AND' and isinstance(child.get('val'), list) for child in children_nodes):
					common_nodes, modified_and_children = _extract_common_and_children(children_nodes)

					if common_nodes:
						changed_any = True
						new_nor_children = [] # This will be the new children of the OR node (that was originally NOR)

						# Add NOT for each common node (!A)
						for common in common_nodes:
							# If common is 'x = no', negate to 'x = yes' directly
							if common.get('val') == 'no':
								new_sibling = copy.deepcopy(common)
								new_sibling['val'] = 'yes'
								new_nor_children.append(new_sibling)
							# If common is NOT={x}, negate to 'x' directly (if simple)
							elif common.get('key') == 'NOT' and isinstance(common.get('val'), list):
								# Simplistic unwrap, might need more robust handling
								new_nor_children.extend([copy.deepcopy(c) for c in common['val']])
							# Otherwise wrap in NOT
							else:
								new_not = {'key': 'NOT', 'op': '=', 'val': [copy.deepcopy(common)], 'type': 'node'}
								new_nor_children.append(new_not)

						print("Simplified common factors of AND", file=sys.stderr)
						# Add the remaining NOR part ( !(B|C) )
						# This becomes a new NOR block with the modified AND children
						# The comments from the original NOR block should be passed down.
						cm_open_val = node.get('_cm_open')
						cm_close_val = node.get('_cm_close')

						remaining_nor_node = {'key': 'NOR', 'op': '=', 'val': modified_and_children, 'type': 'node'}
						if cm_open_val: remaining_nor_node['_cm_open'] = cm_open_val
						if cm_close_val: remaining_nor_node['_cm_close'] = cm_close_val

						new_nor_children.append(remaining_nor_node)

						# Transform the original NOR node into an OR node with the new children
						node['key'] = 'OR'
						node['op'] = '=' # OR typically uses '=' as its operator if there's no specific one
						node['val'] = new_nor_children
						# Clear specific comments that were moved to remaining_nor_node
						if '_cm_open' in node: del node['_cm_open']
						if '_cm_close' in node: del node['_cm_close']
						key = 'OR'

			elif key == 'NOT':
				children_nodes = [n for n in node['val'] if n['type'] == 'node']
				if len(children_nodes) > 1:
					# 'NOT = { a b }' is how the script writes 'none of them', so it takes the
					# NOR spelling - '_fold_not_shapes' owns it. A conjunction the tool negates is
					# written as 'NAND' at the point it is created ('_not_node'), so no such
					# statement ever reaches this branch.
					_fold_not_shapes(node, guaranteed)
					changed_any = True
				elif len(children_nodes) == 1:
					child = children_nodes[0]

					# NOT = { any_... } ---> count_... = { count = 0 limit = { ... } }
					child_key = child.get('key', '')
					# A scope block under a negation is left exactly as written: 'NOT = { X = { A } }'
					# already means 'not(X exists AND A)', and the negation itself states the
					# optionality - rewriting it to 'NOT = { X? = { A } }' only restates it and turns
					# a perfectly idiomatic trigger into a strange one for no reason. We also never
					# push the negation into a block whose scope may be missing (guarded below).
					if USE_COUNT_TRIGGERS and child_key.startswith('any_') and isinstance(child.get('val'), list) and not child_key == 'any_owned_pop_amount':
						cm_open = node.get('_cm_open') # Get comment
						count_key = 'count_' + child_key[4:]
						count_node = {'key': 'count', 'op': '=', 'val': '0', 'type': 'node'}
						limit_node = {'key': 'limit', 'op': '=', 'val': child.get('val'), 'type': 'node'}

						node['key'] = count_key
						node['op'] = '='
						node['val'] = [count_node, limit_node]

						if cm_open:
							node['_cm_open'] = cm_open # Put it back
						elif '_cm_open' in node:
							del node['_cm_open']

						if '_cm_close' in node: del node['_cm_close']
						changed_any = True
						print(f"Converted NOT={{{child_key}}} to {count_key}", file=sys.stderr)
					else:
						# The NOT block is redundant. It can be replaced by its negated child.
						child_copy = copy.deepcopy(child)
						if _negate_numerical_comparison_recursively(child_copy, guaranteed_scopes=guaranteed):
							# if we just created a count_... with count != 0, convert to any_
							child_key = child_copy.get('key', '')
							if child_key.startswith('count_') and isinstance(child_copy.get('val'), list):
								children_nodes_2 = [n for n in child_copy['val'] if n['type'] == 'node']
								count_comparison_node = None
								limit_node = None
								for child2 in children_nodes_2:
									if child2.get('key') == 'count' and child2.get('op') in ('!=') and child2.get('val') == '0':
										count_comparison_node = child2
									if child2.get('key') == 'limit' and isinstance(child2.get('val'), list):
										limit_node = child2

								other_children = [c for c in children_nodes_2 if c not in [count_comparison_node, limit_node]]

								if count_comparison_node and limit_node and not other_children:
									any_key = 'any_' + child_key[6:]
									comments_from_count_block = [c for c in child_copy['val'] if c['type'] == 'comment']
									child_copy['key'] = any_key
									child_copy['op'] = '='
									child_copy['val'] = comments_from_count_block + limit_node.get('val')
									changed_any = True
									print(f"Converted NOT={{{child_key}=0}} to {any_key}", file=sys.stderr)

							# Hoist the entire modified structure up to replace the NOT node
							cm_open = node.get('_cm_open')
							if cm_open:
								child_copy['_cm_open'] = cm_open + child_copy.get('_cm_open', '')

							# Replace the node's data with the child's data
							for k in list(node.keys()):
								if k not in ['type', '_cm_preceding']:
									del node[k]
							for k, v in child_copy.items():
								if k not in ['type', '_cm_preceding']:
									node[k] = v

							print(f"Simplified NOT={{{child_key}}} by negating numerical comparison", file=sys.stderr)
							changed_any = True
						elif _fold_not_shapes(node, guaranteed):
							changed_any = True
							key = node['key']
						# Simplification for `NOT = { key = yes }` to `key = no`
						elif child.get('val') == 'yes' and not isinstance(child.get('val'), list):
							cm_open = node.get('_cm_open')
							node['key'] = child['key']
							node['op'] = child['op']
							node['val'] = 'no'

							new_inline = child.get('_cm_inline', '')
							if cm_open:
								new_inline = new_inline + cm_open

							if new_inline:
								node['_cm_inline'] = new_inline
							elif '_cm_inline' in node:
								del node['_cm_inline']

							if '_cm_open' in node: del node['_cm_open']
							if '_cm_close' in node: del node['_cm_close']
							changed_any = True
						# Simplification for `NOT = { key = no }` to `key = yes`
						elif child.get('val') == 'no' and not isinstance(child.get('val'), list):
							cm_open = node.get('_cm_open')
							node['key'] = child['key']
							node['op'] = child['op']
							node['val'] = 'yes'

							new_inline = child.get('_cm_inline', '')
							if cm_open:
								new_inline = new_inline + cm_open

							if new_inline:
								node['_cm_inline'] = new_inline
							elif '_cm_inline' in node:
								del node['_cm_inline']

							if '_cm_open' in node: del node['_cm_open']
							if '_cm_close' in node: del node['_cm_close']
							changed_any = True
						# Simplification for `NOT = { A = { B = yes } }` to `A = { B = no }`.
						elif isinstance(child.get('val'), list):
							grandchildren = [gc for gc in child.get('val') if gc['type'] == 'node']
							if len(grandchildren) == 1:
								grandchild = grandchildren[0]
								child_key = child.get('key', '')
								# NOT = { scope = { OR = ... } } -> scope = { NOR = ... }
								if grandchild.get('key') == 'OR' and isinstance(grandchild.get('val'), list) and not child_key.startswith('any_') and not child_key.startswith('count_') and child_key not in NON_NEGATABLE_SCOPES and not _is_safe_nav_key(child_key):
									grandchild['key'] = 'NOR'
									# Hoist child up to replace the NOT node
									node['key'] = child['key']
									node['op'] = child['op']
									node['val'] = child['val']
									# Transfer comments
									if '_cm_open' in child: node['_cm_open'] = child['_cm_open']
									elif '_cm_open' in node: del node['_cm_open']
									if '_cm_close' in child: node['_cm_close'] = child['_cm_close']
									elif '_cm_close' in node: del node['_cm_close']
									changed_any = True
									print("Created NOR from NOT-scope-OR", file=sys.stderr)
								elif grandchild.get('val') == 'yes' and not isinstance(grandchild.get('val'), list) and not child_key.startswith(TRIGGER_QUANTIFIER) and not _is_safe_nav_key(child_key):
									grandchild['val'] = 'no'

									# Hoist child up to replace the NOT node
									node['key'] = child['key']
									node['op'] = child['op']
									node['val'] = child['val']

									# Transfer comments
									if '_cm_open' in child: node['_cm_open'] = child['_cm_open']
									elif '_cm_open' in node: del node['_cm_open']

									if '_cm_close' in child: node['_cm_close'] = child['_cm_close']
									elif '_cm_close' in node: del node['_cm_close']

									changed_any = True
								# A '?' block is never negated by flipping its content: 'not(E and C)' is
								# not 'E and not C', so the wrapper has to stay.
								elif grandchild.get('val') == 'no' and not isinstance(grandchild.get('val'), list) and not child_key.startswith(TRIGGER_QUANTIFIER) and not _is_safe_nav_key(child_key):
									grandchild['val'] = 'yes'

									# Hoist child up to replace the NOT node
									node['key'] = child['key']
									node['op'] = child['op']
									node['val'] = child['val']

									# Transfer comments
									if '_cm_open' in child: node['_cm_open'] = child['_cm_open']
									elif '_cm_open' in node: del node['_cm_open']

									if '_cm_close' in child: node['_cm_close'] = child['_cm_close']
									elif '_cm_close' in node: del node['_cm_close']

									changed_any = True

								# `NOT = { scope = { NOT = { C } } }` cancels while the scope exists
								# (the assumption used throughout): 'not(not C)' is 'C', so the whole
								# thing folds to `scope = { C }`. Only real scopes qualify - inside
								# `any_`/`count_` a NOT changes what the block means, so those keep
								# their shape (and never reach this branch anyway).
								elif (grandchild.get('key') == 'NOT' and isinstance(grandchild.get('val'), list)
										and _is_known_scope(child_key) and not child_key.startswith(TRIGGER_QUANTIFIER)
										and child_key not in NON_NEGATABLE_SCOPES and not _is_safe_nav_key(child_key)
										# both NOT nodes disappear, so a comment attached to either one
										# would be lost - leave such a block alone then. comments on the
										# scope block itself travel with it and are kept verbatim.
										and not any(m in node for m in ('_cm_open', '_cm_inline', '_cm_close'))
										and not any(c.get('type') == 'comment' for c in node.get('val', []))
										and not any(m in grandchild for m in ('_cm_open', '_cm_inline', '_cm_close'))):
									node['key'] = child['key']
									node['op'] = child['op']
									node['val'] = ([c for c in child.get('val', []) if c.get('type') == 'comment']
										+ list(grandchild.get('val', [])))
									for _cm in ('_cm_open', '_cm_inline', '_cm_close'):
										if _cm in child:
											node[_cm] = child[_cm]
										elif _cm in node:
											del node[_cm]
									node.pop('_fp', None)
									changed_any = True
									print(f"Cancelled double negation across scope {child_key}", file=sys.stderr)

			elif key == 'NAND':
				children_nodes = [n for n in node['val'] if n['type'] == 'node']
				# 'NAND = { exists = X  X = { C } }' means 'not(E and C)', i.e. 'not E or not C'.
				# It must never be folded into 'X? = { ... }': that reads 'E and not C' and drops
				# the guard's negation (00_rules.txt, can_release_vassal). Expand it into the OR
				# with the existence guard kept explicit instead.
				expanded = False
				if len(children_nodes) == 2:
					guard = next((c for c in children_nodes
						if c.get('key') == 'exists' and not isinstance(c.get('val'), list) and c.get('val')), None)
					block = None
					if guard is not None:
						block = next((c for c in children_nodes if c is not guard
							and str(c.get('key', '')) == str(guard.get('val'))
							and isinstance(c.get('val'), list)), None)
					if guard is not None and block is not None and not _is_safe_nav_key(block.get('key')):
						comments = [c for c in node['val'] if c['type'] == 'comment']
						if _ACTIVE_SAFE_NAV == 'fold':
							# With safe navigation wanted the compact spelling is the better one:
							# 'not(E and C)' is 'NOT = { X? = { C } }', because the '?' block
							# re-asserts the very existence the guard checked - the block content
							# is therefore left untouched (00_rules.txt, can_add_claim).
							inner = copy.deepcopy(block)
							inner['key'] = str(inner['key']) + '?'
							node['key'] = 'NOT'
							node['op'] = '='
							node['val'] = comments + [inner]
							node.pop('_fp', None)
							changed_any = True
							expanded = True
							key = 'NOT'
							print("Folded a NAND of an existence guard into 'NOT = { X? = { ... } }'", file=sys.stderr)
						# Without safe navigation the pair has no shorter spelling that keeps the guard's
						# negation, so the NAND stays exactly as it is - and the OR form of the same pair
						# folds back into it (see '_or_negation_scope_fold').
				if not expanded and _fold_nand_of_negations(node):
					changed_any = True
					key = node['key']
				elif not expanded and len(children_nodes) == 1:
					node['key'] = 'NOT'
					changed_any = True
					key = 'NOT'

			elif key == 'owner':
				children_nodes = [n for n in node['val'] if n['type'] == 'node']
				if len(children_nodes) == 1:
					child = children_nodes[0]
					if child.get('key') in ('is_same_empire', 'is_same_value'):
						# The block becomes a leaf, so a comment written on its braces has no brace
						# left to sit on ('owner = { is_same_value = root } # owner is me' lost it) -
						# every comment of the pair moves onto the leaf line.
						carried = ''.join(part for part in (
							child.get('_cm_inline', ''),
							child.get('_cm_open', ''),
							child.get('_cm_close', ''),
							node.pop('_cm_open', '') or '',
							node.pop('_cm_close', '') or '',
						) if part)
						if carried.strip():
							node['_cm_inline'] = carried.rstrip()
						node['key'] = 'is_owned_by'
						node['op'] = child.get('op')
						node['val'] = child.get('val')
						changed_any = True

			elif key == 'random_list':
				children = node.get('val', [])
				child_nodes = [c for c in children if c['type'] == 'node']
				if len(child_nodes) == 2:
					if all(isinstance(c.get('val'), list) and is_decimal_re.match(c.get('key', '')) for c in child_nodes):
						# Identify empty and non-empty children
						empty_child = None
						non_empty_child = None
						for c in child_nodes:
							if not any(gc['type'] == 'node' for gc in c['val']):
								empty_child = c
							else:
								non_empty_child = c

						if empty_child and non_empty_child:
							# Check for modifiers in non-empty child
							non_empty_subnodes = [gc for gc in non_empty_child['val'] if gc['type'] == 'node']
							modifiers = [gc for gc in non_empty_subnodes if gc.get('key') == 'modifier']
							complex_modifiers = [gc for gc in non_empty_subnodes if gc.get('key') == 'complex_trigger_modifier']

							should_optimize = False
							strategy = 'basic' # or 'if_wrap'
							modifier_to_wrap = None
							comments_to_move_ids = set()
							moved_comments_text = []

							if not complex_modifiers:
								if len(modifiers) == 0:
									should_optimize = True
								elif len(modifiers) == 1:
									# Check for factor = 0
									mod = modifiers[0]
									# Find 'factor' node
									factor_node = next((gc for gc in mod.get('val', []) if gc['type'] == 'node' and gc.get('key') == 'factor'), None)
									if factor_node and str(factor_node.get('val', '')).strip() == '0':
										should_optimize = True
										strategy = 'if_wrap'
										modifier_to_wrap = mod

										# Identify comments preceding the modifier
										temp_comments = []
										for gc in non_empty_child.get('val', []):
											if gc['type'] == 'comment':
												temp_comments.append(gc)
											elif gc['type'] == 'node':
												if id(gc) == id(modifier_to_wrap):
													# Found modifier, these are the comments to move
													for tc in temp_comments:
														comments_to_move_ids.add(id(tc))
														# Extract text val (usually includes #)
														moved_comments_text.append(tc['val'])
												# Reset after any node
												temp_comments = []

							if should_optimize:
								try:
									weight_empty = float(empty_child['key'])
									weight_non_empty = float(non_empty_child['key'])
									total_weight = weight_empty + weight_non_empty
									if total_weight > 0:
										chance = round(weight_non_empty / total_weight * 100, 1)
										chance_str = f"{chance:g}"

										# Prepare new content for 'random' block
										new_random_content = []
										# Add chance first
										chance_node = {'key': 'chance', 'op': '=', 'val': chance_str, 'type': 'node'}

										# Copy inline comment from non-empty child
										used_open_as_inline = False
										if non_empty_child.get('_cm_inline'):
											chance_node['_cm_inline'] = non_empty_child['_cm_inline']
										elif non_empty_child.get('_cm_open'):
											# Use _cm_open as inline comment for chance
											chance_node['_cm_inline'] = non_empty_child['_cm_open']
											used_open_as_inline = True

										new_random_content.append(chance_node)

										# Iterate original children to preserve comments/structure
										for c in children:
											if c['type'] == 'comment':
												new_random_content.append(c)
											elif c['type'] == 'node':
												if id(c) == id(non_empty_child):
													if c.get('_cm_open'):
														if not used_open_as_inline:
															new_random_content.append({'type': 'comment', 'val': c['_cm_open'].strip()})

													# Add content (skipping modifier if wrapping)
													if strategy == 'basic':
														new_random_content.extend(c['val'])
													elif strategy == 'if_wrap':
														for gc in c['val']:
															if gc['type'] == 'node' and id(gc) == id(modifier_to_wrap):
																continue
															if gc['type'] == 'comment' and id(gc) in comments_to_move_ids:
																continue
															new_random_content.append(gc)

													if c.get('_cm_close'):
														new_random_content.append({'type': 'comment', 'val': c['_cm_close'].strip()})

												elif id(c) == id(empty_child):
													# Preserve comments from empty child
													if c.get('_cm_open'):
														new_random_content.append({'type': 'comment', 'val': c['_cm_open'].strip()})
													if isinstance(c.get('val'), list):
														for inner in c['val']:
															if inner['type'] == 'comment':
																new_random_content.append(inner)
													if c.get('_cm_close'):
														new_random_content.append({'type': 'comment', 'val': c['_cm_close'].strip()})

										if strategy == 'basic':
											node['key'] = 'random'
											node['op'] = '='
											node['val'] = new_random_content
											changed_any = True
											print(f"Optimized random_list to random with chance {chance_str}", file=sys.stderr)

										elif strategy == 'if_wrap':
											# Create IF structure
											# limit = { NOT = { modifier_triggers } }
											mod_triggers = []
											for mc in modifier_to_wrap.get('val', []):
												if mc['type'] == 'node' and mc.get('key') == 'factor':
													continue
												mod_triggers.append(mc)

											# The modifier's triggers are AND'd, so negating them all is
											# the 'NAND' spelling ('_not_node').
											not_block = _not_node(mod_triggers)
											limit_block = {'key': 'limit', 'op': '=', 'val': [not_block], 'type': 'node'}

											random_block = {'key': 'random', 'op': '=', 'val': new_random_content, 'type': 'node'}

											node['key'] = 'if'
											node['op'] = '='
											node['val'] = [limit_block, random_block]

											# Handle moved comments by appending them to new_list BEFORE the node
											if moved_comments_text:
												# Join with newlines
												comments_str = "\n".join(moved_comments_text)
												comment_node = {'type': 'comment', 'val': comments_str}
												new_list.append(comment_node)

											changed_any = True
											print(f"Optimized random_list to if-random with chance {chance_str}", file=sys.stderr)

								except (ValueError, ZeroDivisionError):
									pass

			elif key == 'OR':
				# New optimization: (A AND B) OR (NOT B) => (NOT B) OR A
				made_change_ab_not_b = True
				while made_change_ab_not_b:
					made_change_ab_not_b = False
					or_children_nodes = [c for c in node['val'] if c['type'] == 'node']
					and_blocks = [c for c in or_children_nodes if c.get('key') == 'AND' and isinstance(c.get('val'), list)]
					other_nodes = [c for c in or_children_nodes if not (c.get('key') == 'AND' and isinstance(c.get('val'), list))]

					if not (and_blocks and other_nodes):
						break

					and_block_to_process, other_node_to_process, and_child_to_remove = None, None, None

					for and_block in and_blocks:
						and_children = [c for c in and_block['val'] if c['type'] == 'node']
						for other_node in other_nodes:
							for and_child in and_children:
								if _is_negation(and_child, other_node):
									and_block_to_process, other_node_to_process, and_child_to_remove = and_block, other_node, and_child
									break
							if and_child_to_remove: break
						if and_child_to_remove: break

					if and_child_to_remove:
						changed_any = True
						made_change_ab_not_b = True
						print("Simplified OR structure based on (A and B) or !B -> !B or A", file=sys.stderr)

						remove_fp = _node_fingerprint(and_child_to_remove)
						A_content = [c for c in and_block_to_process['val'] if _node_fingerprint(c) != remove_fp or not nodes_are_equal(c, and_child_to_remove)]
						A_nodes = [c for c in A_content if c['type'] == 'node']
						not_B_node = other_node_to_process

						A_to_insert = []
						if len(A_nodes) == 1:
							A_to_insert = A_content
						elif len(A_nodes) > 1:
							and_block_to_process['val'] = A_content
							A_to_insert = [and_block_to_process]

						new_or_children = []
						and_block_found, other_node_found = False, False

						for or_child in node['val']:
							is_and = nodes_are_equal(or_child, and_block_to_process)
							is_not_b = nodes_are_equal(or_child, other_node_to_process)

							if not and_block_found and not other_node_found:
								if is_and:
									new_or_children.append(not_B_node)
									new_or_children.extend(A_to_insert)
									and_block_found = True
								elif is_not_b:
									new_or_children.append(not_B_node)
									# We don't append A_to_insert here, we wait until we find the AND block
									other_node_found = True
								else:
									new_or_children.append(or_child)
							else:
								if is_and and not and_block_found:
									# Found the AND block, and we already found !B earlier
									new_or_children.extend(A_to_insert)
									and_block_found = True
								elif is_not_b and not other_node_found:
									other_node_found = True # Skip
								elif not is_and and not is_not_b:
									new_or_children.append(or_child)

						node['val'] = new_or_children
						continue # Restart while loop

				children = [n for n in node['val'] if n['type'] == 'node']

				# NAND <=> OR = { '(NO)'/AND(\1NO/NOR)' ... }
				# (NOT A) OR (A AND (NOT C))  <=> NAND = { A, C }
				if len(children) == 2:
					c1, c2 = children[0], children[1]

					not_a_node, a_node, and_node = None, None, None

					if c1.get('key') == 'AND' and isinstance(c1.get('val'), list):
						and_node = c1
						not_a_node_candidate = c2
					elif c2.get('key') == 'AND' and isinstance(c2.get('val'), list):
						and_node = c2
						not_a_node_candidate = c1

					if and_node:
						# Identify 'A' and 'NOT C' inside the AND block
						and_children = [n for n in and_node['val'] if n['type'] == 'node']
						not_c_node, a_node_candidate = None, None

						for child in and_children:
							# Find 'NOT C'
							if child.get('key') == 'NOT' and isinstance(child.get('val'), list):
								not_c_node = child
							# Find 'A'
							else:
								a_node_candidate = child

						# Now check if the other node is 'NOT A'
						if a_node_candidate:
							# Case 1: not_a_node is `key = no` and a_node is `key = yes`
							if not_a_node_candidate.get('val') == 'no' and \
							   a_node_candidate.get('key') == not_a_node_candidate.get('key') and \
							   a_node_candidate.get('val') == 'yes':
								a_node, not_a_node = a_node_candidate, not_a_node_candidate
							# Case 2: not_a_node is `NOT { A }`
							elif not_a_node_candidate.get('key') == 'NOT' and isinstance(not_a_node_candidate.get('val'), list):
								not_a_children = [n for n in not_a_node_candidate['val'] if n['type'] == 'node']
								if len(not_a_children) == 1 and nodes_are_equal(not_a_children[0], a_node_candidate):
									a_node, not_a_node = a_node_candidate, not_a_node_candidate

						if a_node and not_a_node and not_c_node:
							c_nodes = [n for n in not_c_node['val'] if n['type'] == 'node']
							node['key'] = 'NAND'
							node['val'] = [a_node] + c_nodes
							changed_any = True
							print("Created NAND from OR-AND structure", file=sys.stderr)

				# NAND <=> OR = { NOT ... }
				if all(child.get('key') == 'NOT' and isinstance(child.get('val'), list) for child in children) \
						and not any(c['type'] == 'raw_block' for c in node['val']):
					# Walk the OR's own children, not just the negations: a comment written
					# between the arms ('crisis_events_3.txt': '# Synthetically Ascended
					# Empires') describes the arm behind it and has to keep its place inside the
					# NAND - rebuilding from the negations alone would drop it. A switch block in
					# the OR is script, not a negation, so that shape stays an OR.
					new_children = []
					for item in node['val']:
						if item['type'] == 'comment':
							new_children.append(item)
							continue
						not_children = [n for n in item['val'] if n['type'] == 'node']
						new_children.extend(not_children)
					node['key'] = 'NAND'
					node['val'] = new_children
					changed_any = True
					print("Created NAND from OR-NOT structure", file=sys.stderr)

				# NAND <=> OR = { 'NO'/'NOT' ... }
				elif all(_can_be_negation(n, guaranteed) for n in children) and any(n.get('key') in NEGATION_LOGIC_KEYS or n.get('val') == 'no' for n in children):
					new_children = []
					for item in node['val']:
						if item['type'] == 'comment':
							new_children.append(item)
						else:
							new_children.extend(_get_positive_form(item, guaranteed))
					# Every child has to be able to be a negation. One that can only be negated by
					# wrapping it in a NOT would put a double negation inside the NAND - that OR
					# stays as it is, unless it is the one positive child of a wide OR below.
					if not any(item.get('type') == 'node' and str(item.get('key')) == 'NOT'
							for item in new_children):
						node['key'] = 'NAND'
						node['val'] = new_children
						changed_any = True
						print("Created NAND from OR-NO/NOT structure", file=sys.stderr)

				# NAND <=> OR = { 'NO'/'NOT' ..., one child that cannot be negated } - wide OR only.
				# 'OR = { a = no  b = no  c = no  D }' is 'NAND = { a = yes  b = yes  c = yes
				# NOT = { D } }': the one double negation there is cheaper than the three negations
				# it replaces. '_fold_nand_of_negations' keeps exactly this shape (a NAND of more
				# than three children with a single double negation), so the pair is a fixpoint.
				elif len(children) > 3 and sum(1 for n in children
						if not _can_be_negation(n, guaranteed)) == 1:
					new_children = []
					for item in node['val']:
						if item['type'] == 'comment':
							new_children.append(item)
						elif _can_be_negation(item, guaranteed):
							new_children.extend(_get_positive_form(item, guaranteed))
						else:
							new_children.append({'key': 'NOT', 'op': '=', 'val': [item], 'type': 'node'})
					node['key'] = 'NAND'
					node['val'] = new_children
					changed_any = True
					print("Created NAND from a wide OR with one positive child", file=sys.stderr)

				# NAND => MERGE OR = no/NOT, NAND
				nand_children = [c for c in children if c.get('key') == 'NAND']
				if len(nand_children) == 1:
					other_children = [c for c in children if c.get('key') != 'NAND']
					if all((child.get('key') == 'NOT' and isinstance(child.get('val'), list)) or (child.get('val') == 'no') for child in other_children):
						new_nand_children = [n for n in nand_children[0].get('val', []) if n['type'] == 'node']
						for child in other_children:
							if child.get('key') == 'NOT':
								new_nand_children.extend([n for n in child['val'] if n['type'] == 'node'])
							elif child.get('val') == 'no':
								child['val'] = 'yes'
								new_nand_children.append(child)

						node['key'] = 'NAND'
						node['val'] = new_nand_children
						changed_any = True
						print("Merged into NAND from OR-NO/NOT/NAND structure", file=sys.stderr)

				if len(children) > 1:
					# Hoisting the shared conditions out of the ORs is 'A AND (B or C)' only when
					# the list they are hoisted into is conjunctive. Inside an OR/NOR/NOT (or a
					# counted list) the siblings are ORed instead, so 'o AND t AND (r1 or r2)'
					# would silently become 'o OR t OR (r1 or r2)' - the same guard the scope
					# guards use further down.
					# Each arm's conjunctive reading is asked for once and reused by the guard, the
					# comparison and the rebuild.
					views = [_conjunctive_view(child) for child in children]
					if (parent_key not in GUARD_INHERIT_BLOCKED
							and not parent_key.startswith(TRIGGER_QUANTIFIER)
							and not parent_key.startswith(EFFECT_QUANTIFIER)
							and all(view is not None for view in views)):
						common_nodes, modified_children = _extract_common_and_children(
							[_conjunctive_block(child, view) for child, view in zip(children, views)])

						# A leaf one arm only shares through a nested NOR ('AND = { S NOR = { X G } }' against
						# 'NOR = { S G }', 'story_events.txt' story.2) is invisible to the comparison above,
						# which stops at the arms' own children. Reading one level deeper is a second walk over
						# every arm, so it only happens when there is a NOR to open up - and then the arms
						# are rebuilt from that reading by the same extraction.
						if not common_nodes and _has_nested_nor(views):
							common_nodes, modified_children = _extract_common_and_children(
								[_conjunctive_block(child, _conjunctive_view(child, expand=True))
									for child in children])

						# A branch whose nodes are all common is 'true', and 'X or true' is true -
						# hoisting would leave an empty 'AND = { }' behind. That shape is absorption;
						# the factoring below collapses the OR instead.
						branch_left = all(any(n['type'] == 'node' for n in block['val'])
								for block in modified_children)
						if common_nodes and branch_left:
							changed_any = True
							for common in common_nodes:
								new_list.append(copy.deepcopy(common))
							# Replace the AND blocks where they are: rebuilding the whole list from
							# 'modified_children' would drop the OR's own comment children.
							# Every node child is an arm - that is what the guard above just checked - so the
							# modified blocks line up with them. Comments go back untouched: rebuilding the whole
							# list from 'modified_children' would drop the OR's own comment children.
							rebuilt = []
							modified_iter = iter(modified_children)
							for child in node['val']:
								if child.get('type') == 'node':
									rebuilt.append(next(modified_iter, child))
								else:
									rebuilt.append(child)
							node['val'] = rebuilt
							print("Simplified common factors of AND", file=sys.stderr)

					# The hoist above needs a conjunctive list around the OR and every child to be
					# an AND. Where either fails - an OR that also holds a NOT, which is what the
					# implication rewrite leaves behind when its limit was a NOR of two ANDs - the
					# ANDs can still be factored among themselves, because '(A and B and C) or
					# (A and B and D)' is 'A and B and (C or D)' wherever the OR sits.
					factored_children, factored = _factor_or_ands(node['val'])
					if factored:
						node['val'] = factored_children
						changed_any = True
						print("Factored common leaves of AND children into a nested OR", file=sys.stderr)
		else:
			# Normalization Rule for leaf nodes: convert < 1 or <= 0 to = 0 for non-negative triggers
			if key.startswith(('count_', 'num_')):
				op = node.get('op')
				val = str(node.get('val', ''))
				if op == '<' and val == '1':
					node['op'] = '='
					node['val'] = '0'
					changed_any = True
					print(f"Normalized {key} < 1 to = 0", file=sys.stderr)
				elif op == '<=' and val == '0':
					node['op'] = '='
					node['val'] = '0'
					changed_any = True
					print(f"Normalized {key} <= 0 to = 0", file=sys.stderr)
				elif op == '!=' and val == '0':
					node['op'] = '>'
					changed_any = True
					print(f"Normalized {key} != 0 to > 0", file=sys.stderr)

		new_list.append(node)
	# The stages above splice children into this list, so a 'NOT' or a nested block they
	# expose has not been spelled out by the walk that opens this call. Settling the list here
	# keeps that work in this pass instead of another one over the whole file.
	node_list, settled = _settle_list(new_list, parent_key, guaranteed)
	if settled:
		changed_any = True
	return node_list, changed_any

# --- 8. Output Builder ---
# Define keys that should always be forced compact if they have no operator or are simple lists
# force_compact_keys = {"atmosphere_color", "value"} # for 'key_val' , "hsv", "rgb", "rgb255"
force_compact_keys = {"hsv", "rgb", "rgb255"} # for 'key_val' , "color"
compact_nodes = (
	"_event", "switch", "tags", "NOT", "_technology", "_offset", "_flag", "flags", "_opinion_modifier", "_variable", "give_tech_no_error_effect", "colors",
	"_opinion_modifier", "add_ship_type_from_debris", "position", "color",
	"leader_class",
) # Never LB if possible
not_compact_nodes = (
	"cost", "upkeep", "produces", "NOR", "OR", "NAND", "AND", "hidden_effect", "init_effect", "effect", "trigger", "default",
	"settings", "weight", "pop_amount_change_category", "ai_weight", "custom_tooltip", "parameters"
) # Always LB
not_compact_nodes += NON_NEGATABLE_SCOPES

# root_nodes = ("trigger", "pre_triggers", "modifier", "immediate", "ai_weight", "potential", "weight_modifier", "building_sets", "potential", "destroy_trigger", "resources")
normal_nodes = (
	"limit", 'trigger', "add_resource", "ai_chance", "traits", "civics", "ethos", "modify_species", "change_species_characteristics",
	"custom_tooltip"
) # If > 1 item LB
# space_tags_in_event_root = ("archaeology = yes", "diplomatic = yes") # TODO
extra_space_nodes = ("inline_script", "weight") # TODO: this nodes are surounded by extra LF (except they are the last child or surounded by comments or another extra_space_node of same type.

def should_be_compact(node):
	if not isinstance(node.get('val'), list): return False
	children = node['val']
	if not children: return True
	key = str(node.get('key', ''))

	if any(child.get('type') in ('comment', 'raw_block') for child in children): return False
	if node.get('_cm_open'): return False

	# Special Case: hsv { ... } etc. (operator-less blocks)
	# Usually simple data lists, should be compact
	if node.get('op') == '=':
		val_key = node.get('val_key','')
		if val_key and val_key in force_compact_keys:
			# print(f"compact key {val_key}") # DEBUG
			return True

	logic_children = [c for c in children if c['type'] == 'node']
	children_len = len(logic_children)
	if children_len > 1 and key in normal_nodes: return False
	# A trailing comment is written after the block's own closing brace, and it only stays
	# there if that brace is the first one on its line. A compact body puts the closing brace
	# of every block child in front of it, and reading that line back hands the comment to
	# that child instead - 'owner = { a  b = { x } } # why' came back as 'b' carrying the
	# comment, which then blocked compacting and spread the block out on the next run
	# (biogenesis_events.txt). Such a block keeps its layout.
	if node.get('_cm_close') and any(isinstance(child.get('val'), list) for child in children
			if child['type'] == 'node'):
		return False
	if children_len > 2 and not key.endswith(compact_nodes): return False
	# Ignore detailed child check
	if (children_len == 1 and
		(
			key.endswith(compact_nodes) or
			(
				key[-1].isdigit() and is_decimal_re.match(key)
			)
		)
		and should_be_compact(logic_children[0])
		):
		return True

	# Do not check _cm_close here, it's irrelevant to compactness inside the block
	cm_close = node.get('_cm_close', '') # Strong indicator it could be compact
	cm_inline = ''
	# if cm_close: return True
	total_len = len(key) / 2 + 5

	# 1 - 2 child nodes
	for child in logic_children:
		ckey = str(child.get('key', ''))
		val = child.get('val', '')
		# Check 2: If child is a block, return False (enforce multiline for nested blocks)
		if isinstance(val, list):
			if ckey in not_compact_nodes:
				return False
			# A block child that carries a comment cannot be inlined: the comment would end
			# up mid-line (and the renderer would then have to abort and emit the block
			# unindented). Keep such blocks multi-line, mirroring the leaf rule below.
			if child.get('_cm_close') or child.get('_cm_inline'):
				return False
			if not should_be_compact(child): return False
			k_len = len(ckey)
			v_len = len(str(val))
			total_len += k_len + v_len
			continue
		else:
			_cm_inline = child.get('_cm_inline', '')
			_cm_close = child.get('_cm_close', '')
			if _cm_inline or _cm_close: return False
			# TODO # Check 1: Inline comment (comment on the leaf)
			# if cm_inline and _cm_inline: return False
			# if cm_close and _cm_inline: return False
			# else: cm_close = cm_inline = _cm_inline
			# if cm_close and _cm_close: return False
			# else: cm_close = _cm_close
		# Check 3: Length Calculation
		k_len = len(ckey)
		v_len = len(str(val))
		child_len = k_len + v_len + 4
		if not cm_close:
			if children_len == 1:
				if child_len > 60: return False
			else:
				if v_len > 9 and k_len > 29: return False
				if child_len > 48: return False
		total_len += child_len

	if key.endswith(compact_nodes):
	   total_len /= 2
	if total_len > 80 and not cm_close: return False

	return True

def _raw_code_only(line):
	"""The part of a raw line that can hold braces (text blocks, strings and comments removed)."""
	line = re.sub(r'@\[[^\]]*\]|\[\[[^\]]*\]\]', '', line)
	line = re.sub(r'"[^"]*"', '', line)
	line = re.sub(r'#.*', '', line)
	return line


def _reindent_raw_block(raw_val, indent, tab='\t'):
	"""Re-indent the raw text of a hybrid block ('switch', 'inverted_switch').

	The raw text runs from the block's key to its own closing brace. Copying it verbatim kept
	whatever indentation the source had, so a body line written at column 0 (or with spaces)
	stayed collapsed on every run. Each line is now placed at the block's depth plus its own
	brace depth inside the raw text; only the block's own closing brace is removed and
	rewritten. Returns None when the raw text does not end in a closing brace.
	"""
	text = raw_val.rstrip()
	if not text.endswith('}'):
		return None
	text = text[:-1]
	lines = text.split('\n')
	while len(lines) > 1 and lines[-1].strip() == '':
		lines.pop()
	out_lines = [indent + lines[0].strip()]
	depth = 1  # inside the block
	for line in lines[1:]:
		stripped = line.strip()
		if not stripped:
			out_lines.append('')
			continue
		code = _raw_code_only(line)
		closes = stripped.startswith('}')
		level = depth - 1 if closes else depth
		out_lines.append(indent + tab * max(0, level) + stripped)
		net = code.count('{') - code.count('}')
		depth = level + net + (1 if closes else 0)
		if depth < 0:
			return None
	out_lines.append(indent + '}')
	return '\n'.join(out_lines)


def node_to_string(node, depth=0, be_compact=False):
	indent = "\t" * depth
	if node.get('type') == 'comment':
		return f"{indent}{node['val'].rstrip()}"
	if node.get('type') == 'raw_block':
		# A hybrid block ('switch', 'inverted_switch') is script: re-indent it line by line so
		# a body line the source had collapsed (column 0, spaces, mixed) comes back aligned.
		# The template-ish RAW_BLOCKS ('resource_terms', 'in_breach_of', ...) stay verbatim -
		# their leading whitespace can be meaningful.
		if str(node.get('key', '')) in HYBRID_RAW_BLOCKS:
			reindented = _reindent_raw_block(node['val'], indent)
			if reindented is not None:
				return reindented
		content_to_indent = node['val'].rstrip().rstrip('}').rstrip()
		# Ensure the raw content always ends with a newline
		# to make the replace operation consistent for the final '}'
		content_to_indent += f'\n{indent}}}'
		return f"{indent}{content_to_indent}"

	key = node.get('key')
	op = node.get('op', '=')
	# 'rgb { 142 188 241 }' / 'hsv { .. }' are keyed blocks *without* an operator, so 'op' is
	# None. Writing it out spelled 'rgb None {' - Python's None, which is not script at all
	# (common/colors/00_colors.txt and every 'rgb' block it touched): the misplaced 'None'
	# then read back as a value and a block, so the file could never settle.
	op_str = f" {op}" if op else ""

	# 2. Block
	if isinstance(node.get('val'), list):
		children = node['val']
		cm_open = node.get('_cm_open', "")
		cm_close = node.get('_cm_close', "")
		is_compactable = False
		val_key = node.get('val_key','')

		# An empty block is never stretched over two lines: 'any_system_planet_colony = { }'.
		# It has nothing to compact, so the compact heuristic below must not decide this - the
		# spelling is the one the compact path writes, space and all. A comment on either brace
		# needs its two lines, and a hybrid raw block keeps the text it captured.
		if not children and not cm_open and not cm_close and not node.get('_raw'):
			val_key_str = f"{val_key} " if val_key else ""
			return f"{indent}{key}{op_str} {val_key_str}{{ }}"

		# --- Compacting Logic (Based on Heuristic and Depth) ---
		# 1. Determine Compacting Rule based on Key and Depth
		if node.get('op') == '=' and val_key and val_key in force_compact_keys:
			is_compactable = True
		elif (
			not NO_COMPACT and
			not be_compact and
			depth and
			(depth > 1 or key.endswith(compact_nodes)) and
			not key in not_compact_nodes and
			not key.endswith("_effect")
		):
			is_compactable = should_be_compact(node)

		# Parent Node can never be_compact with not compact childs
		if be_compact or is_compactable:
			child_strs = []
			is_compactable = True
			for c in children:
				if not be_compact and not cm_close:
					# Move inline comment to parent, only if parent is not compact
					if c.get('_cm_inline'):
						cm_close = c.get('_cm_inline','')
						del c['_cm_inline']
					elif c.get('_cm_close'):
						cm_close = c.get('_cm_close','')
						del c['_cm_close']
				# This would be an fault of should_be_compact
				elif (be_compact or not cm_close) and (c.get('_cm_inline') or c.get('_cm_close')): # DEBUG: But lets double check
					be_compact = is_compactable = False
					print(f"ERROR:❌ Don't put comments {cm_close} inside a compact block {key}!{(c.get('_cm_inline') or c.get('_cm_close'))}", file=sys.stderr)
					break
				if is_compactable:
					s = node_to_string(c, depth=-1, be_compact=True)
					child_strs.append(s)
			if is_compactable:
				joined_children = " ".join(child_strs)
				val_key_str = f"{val_key} " if val_key else ""
				inner = (" " + joined_children) if joined_children else ""
				return f"{indent}{key}{op_str} {val_key_str}{{{inner} }}{cm_close}"

		# Not compact
		val_key_str = f"{val_key} " if val_key else ""
		lines = [f"{indent}{key}{op_str} {val_key_str}{{{cm_open}"]
		prev_was_header = False
		prev_was_comment = False
		prev_is_block = False

		for i, child in enumerate(children):
			is_comment = child.get('type') == 'comment'
			key = child.get('key')
			is_block = (isinstance(child.get('val'), list) and key not in KEYWORDS_TO_UPPER) or child.get('type') == 'raw_block'

			comment_is_header = False
			if is_comment:
				comment_is_header = child.get('val').startswith('##')
			# Apply general spacing only for depth 0 and 1
			if i and not depth:
				add_space = False
				# General spacing rule: add a line between blocks, but not for comments unless they are headers.
				if (not is_comment and (not prev_was_comment or prev_was_header)) or \
					(comment_is_header and not prev_was_comment) or \
					(is_comment and prev_is_block):
					if is_block or prev_is_block:
						add_space = True
				# Find previous non-comment node to get its key for the user's rule
				prev_node_real = None
				if add_space:
					# Don't add space around nodes that should be compact
					next_node_real = child
					next_key = key
					if is_comment:
						for j in range(i + 1, len(children)):
							if children[j].get('type') != 'comment':
								next_node_real = children[j]
								next_key = next_node_real.get('key')
								break
					next_is_block = isinstance(next_node_real.get('val'), list)
					next_is_fake_block = next_node_real and next_is_block and str(next_key).endswith(compact_nodes)

					if (
						not next_key
						or next_key in NON_NEGATABLE_SCOPES
						or next_key in KEYWORDS_TO_UPPER
						or next_is_fake_block
						or (next_key not in ('planet', 'leader') and SCOPES_RE.match(next_key))
					):
						add_space = False
					else:
						for j in range(i - 1, -1, -1):
							if children[j].get('type') != 'comment':
								prev_node_real = children[j]
								break
						prev_key = prev_node_real.get('key') if prev_node_real else None
						prev_is_block_real = isinstance(prev_node_real.get('val'), list) if prev_node_real else False
						if prev_key == next_key:
							add_space = False
						elif prev_key and (prev_key in NON_NEGATABLE_SCOPES or prev_key in KEYWORDS_TO_UPPER or (prev_is_block_real and prev_key.endswith(compact_nodes))):
							add_space = False


				if str(key).startswith('[['):
					add_space = True
				elif str(key) == ']':
					add_space = False
				else:
					if prev_node_real and prev_node_real.get('key') in ("exists", "optimize_memory" ):
						add_space = False
						# 	print("NO SPACE for:", prev_node_real)
						# else:
						# 	print("SPACE for:", prev_node_real)
				if add_space:
					lines.append("")

			lines.append(node_to_string(child, depth + 1))

			prev_was_header = comment_is_header
			prev_was_comment = is_comment
			prev_is_block = is_block

		lines.append(f"{indent}}}{cm_close}")
		formatted_str = "\n".join(lines)

		if node.get('_raw') and node.get('key') in HYBRID_RAW_BLOCKS:
			raw_val = node['_raw']
			# Simple line count check
			if raw_val.count('\n') < formatted_str.count('\n'):
				# Use the raw content, but with its indentation re-based: copying it verbatim
				# kept whatever the source had, so a collapsed body line (column 0, spaces,
				# mixed) stayed collapsed on every single run.
				reindented = _reindent_raw_block(raw_val, indent)
				if reindented is not None:
					return reindented
				# Fallback for anything unexpected: previous verbatim behaviour.
				# Use raw content, ensuring closing brace is indented correctly
				content_to_indent = raw_val.rstrip().rstrip('}').rstrip()
				content_to_indent += f'\n{indent}}}'
				# The raw text (from start token) likely doesn't have indentation for the first line,
				# so we prepend it.
				return f"{indent}{content_to_indent}"

		return formatted_str

	else:
		val = node.get('val')
		cm_inline = node.get('_cm_inline', "")
		if cm_inline and not cm_inline[0].isspace():
			cm_inline = " " + cm_inline
		if val is None: return f"{indent}{key}{cm_inline}"
		return f"{indent}{key} {op} {val}{cm_inline}"

def _root_comment_run(block_list):
	"""Indexes of the comment lines that sit directly above a root block.

	Such a run belongs to the block that follows it: the comment a block carries on its opening
	brace is printed as the last line of this run (see 'block_to_string'), so this run is exactly
	what the next run parses back. A blank line the file wrote *inside* the run has to stay where
	it is, or the block's own blank line moves above the whole run and the layout drifts.
	"""
	in_run = set()
	run = []
	for index, node in enumerate(block_list):
		if node.get('type') == 'comment':
			run.append(index)
			continue
		if run and node.get('type') == 'node' and isinstance(node.get('val'), list):
			in_run.update(run)
		run = []
	return in_run

def block_to_string(block_list):
	"""Add empty line before ROOT nodes.

	A file never opens with real script: the first sign is an empty line or a comment. So the output
	starts with an empty line whenever the first item is script. A file that opens with a comment
	does not: the comment is the first sign itself, so no empty line is written above it - not the
	one the file may have had in front of the comment and not a second one. It is never doubled, and
	an empty file stays empty.
	"""
	lines = []
	if block_list and block_list[0].get('type') != 'comment':
		lines.append("")
	prev_was_header = False
	prev_was_comment = False
	prev_is_block = False
	prev_node = None
	owner_run = _root_comment_run(block_list)
	i = 0

	for node in block_list:
		is_comment_node = node['type'] == 'comment'
		comment_is_header = False
		is_var = False
		key = None
		is_block = False

		if is_comment_node:
			comment_text = node['val'][1:]
			comment_is_header = comment_text.startswith(('#','}',' }'))
		else:
			comment_is_header = False
			if node['type'] == 'node':
				is_block = isinstance(node['val'], list)
				key = node.get('key', '')
				if key and not is_block and key.startswith('@'):
					is_var = True
			elif node['type'] == 'raw_block':
				is_block = True

		blank = (
			(not is_comment_node and not is_var and i and
			(not prev_was_comment or prev_was_header)) or
			(comment_is_header and not prev_was_comment and i) or
			(is_comment_node and prev_is_block)
		)
		# A blank line the file wrote inside the run above a block is part of that run, not of the
		# block: without it the run and the block glue together and the blank ends up in front of
		# the run after the next save.
		if i in owner_run and node.get('_blank_before'):
			blank = True
		if blank:
			lines.append("")

		i += 1
		prev_was_header = comment_is_header
		prev_was_comment = is_comment_node
		prev_is_block = is_block
		prev_node = node

		cm_open = node.get('_cm_open')
		node_to_print = node
		if cm_open:
			# A top-level block writes the comment from its opening brace on its own line above it,
			# where the next run reads it back as the last line of the comment run - which is what
			# 'owner_run' above understands. A raw block needs this because it is printed from its
			# captured text and never spells that brace itself; a parsed block gets it only here at
			# the root - one level down the comment stays on the brace, the way every nested block
			# in the game files is written.
			lines.append(cm_open.strip())
			node_to_print = node.copy() # Shallow copy is enough
			del node_to_print['_cm_open']

		lines.append(node_to_string(node_to_print, depth=0))
	return "\n".join(lines)

# --- 9. Main ---
def process_text(content):
	global _ACTIVE_SAFE_NAV, _ACTIVE_XOR_FORM
	original_content = content
	del LAST_HINTS[:] # hints belong to this document only
	try:
		content = content.replace('\r\n', '\n')
		tokens = tokenize(content)
		tree = parse(tokens, content)

		_ACTIVE_SAFE_NAV = _resolve_safe_navigation_mode(tree)
		_ACTIVE_XOR_FORM = _resolve_xor_form(tree)
		keys_lowercased = lowercase_keys(tree)
		keys_uppercased = uppercase_keys(tree)
		yes_no_lowercased = lowercase_yes_no_values(tree)
		optimized_tree, logic_changed = optimize_node_list(tree)

		# Re-run until nothing moves. The cap that used to be here (three extra passes) was
		# silently truncating: a file whose cascade needed a fifth pass was handed back half
		# converted, and the next save changed it again. Every pass either rewrites something or
		# reports 'no change', so an uncapped loop ends on its own - the last pass is the proof
		# that there is nothing left, and on an already formatted file it is the only pass.
		while logic_changed:
			_clear_fingerprints(optimized_tree)
			optimized_tree, logic_changed = optimize_node_list(optimized_tree)

		# Clean up cached fingerprints before generating output
		_clear_fingerprints(optimized_tree)

		# Always re-generate the string to apply formatting changes.
		new_content = block_to_string(optimized_tree)
		if new_content and not new_content.endswith('\n'):
			new_content += '\n'

		# If the content has changed (either by logic or formatting), return it. Hints collected on
		# the way go out once - the extension reads them from the JSON, not from stderr.
		for hint in LAST_HINTS[:10]:
			print("[Logic Optimizer] hint: " + hint, file=sys.stderr)
		if len(LAST_HINTS) > 10:
			print("[Logic Optimizer] hint: ... and %d more" % (len(LAST_HINTS) - 10), file=sys.stderr)
		if new_content.strip() != original_content.strip():
			return new_content, True

		# The empty first line is part of the rule, in both directions: a file that opens with
		# script gets one, a file that opens with a comment does not. Adding it counts as a change
		# even when the rest of the file is already formatted (otherwise this shortcut would hand
		# back the original and the line would only appear in files that needed another rewrite
		# anyway), and so does dropping it. Only that line moves: the rest (line endings, trailing
		# whitespace) stays exactly as written.
		stripped_original = original_content.replace('\r\n', '\n')
		if new_content[:1] == '\n' and stripped_original[:1] != '\n':
			return '\n' + original_content, True
		if new_content[:1] != '\n' and stripped_original[:1] == '\n':
			trimmed = original_content
			while trimmed[:2] == '\r\n' or trimmed[:1] == '\n':
				trimmed = trimmed[2:] if trimmed[:2] == '\r\n' else trimmed[1:]
			return trimmed, True

		return original_content, False
	except Exception as e:
		print(f"[Logic Optimizer] Error: {e}", file=sys.stderr)
		return original_content, False

def check_indentation(text):
	"""Lines whose tab indentation does not match their brace depth (1 tab per level).

	Used by --check-indent. The renderer keeps blocks aligned (including the raw text of
	'switch' blocks), so anything reported here is either a construct it does not model or a
	line that needs another pass.
	"""
	issues = []
	depth = 0
	for index, line in enumerate(text.split('\n')):
		stripped = line.strip()
		if not stripped:
			continue
		code = _raw_code_only(line)
		expected = depth - (1 if stripped.startswith('}') else 0)
		actual = len(line) - len(line.lstrip('\t'))
		if actual != expected:
			issues.append((index + 1, actual, expected, stripped))
		depth += code.count('{') - code.count('}')
		if depth < 0:
			depth = 0
	return issues


if __name__ == "__main__":
	# Force UTF-8 for stdin/stdout to handle unicode correctly across platforms/locales
	if sys.version_info >= (3, 7):
		sys.stdin.reconfigure(encoding='utf-8')
		sys.stdout.reconfigure(encoding='utf-8')
	else:
		sys.stdin = io.TextIOWrapper(sys.stdin.buffer, encoding='utf-8')
		sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8')

	parser = argparse.ArgumentParser()
	parser.add_argument("--no-compact", action="store_true", help="Disable compacting of nodes")
	parser.add_argument("--conditional-conversions", action="store_true",
					help="(BETA, on by default) conditional rewrites: trigger 'if' implication, complementary OR branches, the if/if -> if/else_if reorder and the 'break = yes' rewrites")
	parser.add_argument("--no-conditional-conversions", action="store_true",
					help="Turn those (BETA) conditional rewrites off - this script keeps them on by default, the VS Code extension passes this flag when its setting is off")
	parser.add_argument("--calc-true-if-conversions", action="store_true",
					help="(BETA, on by default) fold an 'exactly one of ...' conditional into a single 'calc_true_if' (or the version-safe OR/NAND pair) - a switch of its own, because it creates a counted trigger rather than re-spelling what is there")
	parser.add_argument("--no-calc-true-if-conversions", action="store_true",
					help="Leave 'exactly one of ...' conditionals in the form they were written in; the VS Code extension passes this flag unless 'paradox-formatter.calcTrueIfConversions' is on")
	parser.add_argument("--safe-navigation", choices=('auto', 'fold', 'revert', 'ignore'), default=None,
						help="Safe navigation handling: auto (mirror the file's style), fold, revert or ignore")
	parser.add_argument("--xor-form", choices=('auto', 'calc_true_if', 'or_nand'), default=None,
					help="How to write an 'exactly one of ...' conditional: auto (mirror the file's style), calc_true_if (one node, Stellaris 2.1+) or or_nand (works in any version)")
	parser.add_argument("--use-safe-navigation", action="store_true", help="Legacy alias for --safe-navigation fold")
	parser.add_argument("--check-indent", action="store_true",
					help="Report lines whose indentation does not match their block depth (stderr, and in the JSON as indent_issues)")
	parser.add_argument("--source-name", default="",
					help="Name printed in front of a hint, e.g. the file being formatted (the extension passes its relative path)")
	parser.add_argument("--any-triggers", action="store_true",
		help="Rewrite count_X = { count > 0 ... } into the any_X spelling (the same statement: at least one); count_X = { count = 0 } becomes NOT = { any_X = ... }")
	parser.add_argument("--count-triggers", action="store_true",
		help="Rewrite any_X = { ... } into count_X = { count >= 1  limit = { ... } }")
	parser.add_argument("--with-vfix", action="store_true",
					help="(dev) tag a repair of broken syntax with an inline '# Vfix' comment, e.g. 'NOT = { # Vfix ...' - for hand-checking a file, not for the extension")
	args, unknown = parser.parse_known_args()

	NO_COMPACT = args.no_compact
	SAFE_NAVIGATION_MODE = args.safe_navigation
	# Name shown in front of a hint - the extension passes the file it is formatting, so a hint can
	# be located without searching the whole file for the condition.
	SOURCE_NAME = args.source_name or ''
	WITH_VFIX = args.with_vfix
	# 'any_' and 'count_' are two spellings of the same quantifier; the default here keeps what the
	# file wrote (both off). The extension passes one of the flags when its setting asks for it.
	if args.any_triggers and not args.count_triggers:
		USE_ANY_TRIGGERS = True
	elif args.count_triggers and not args.any_triggers:
		USE_COUNT_TRIGGERS = True
	# The conditional rewrites are ON by default here: the script is also imported as a library by
	# other tools (mod-updater4.4.py and the like), and the VS Code extension - the one place they
	# default to off - says so explicitly with '--no-conditional-conversions'.
	CONDITIONAL_CONVERSIONS = not args.no_conditional_conversions
	# The 'exactly one' fold is on by default here too, for the same reason; the extension passes
	# '--no-calc-true-if-conversions' unless 'paradox-formatter.calcTrueIfConversions' is on.
	CALC_TRUE_IF_CONVERSIONS = not args.no_calc_true_if_conversions
	XOR_FORM = args.xor_form or 'calc_true_if'
	if SAFE_NAVIGATION_MODE is None and args.use_safe_navigation:
		USE_SAFE_NAVIGATION = True

	stdin_content = sys.stdin.read()
	new_content, changed = process_text(stdin_content)
	output = {
		"content": new_content,
		"changed": changed,
		# Shapes the tool recognised but left alone, so the editor can show them (a stderr line
		# alone is invisible there - it only surfaces when this process fails).
		"hints": list(LAST_HINTS)
	}
	if args.check_indent:
		before = check_indentation(stdin_content)
		after = check_indentation(new_content)
		for line_no, actual, expected, text in before:
			print(f"  input line {line_no}: {actual} tab(s), expected {expected} | {text}", file=sys.stderr)
		print(f"[Logic Optimizer] --check-indent: {len(before)} line(s) in the input, "
			f"{len(after)} left after formatting", file=sys.stderr)
		output["indent_issues"] = [
			{"line": line_no, "tabs": actual, "expected": expected, "text": text}
			for line_no, actual, expected, text in before
		]
		output["indent_issues_after"] = [
			{"line": line_no, "tabs": actual, "expected": expected, "text": text}
			for line_no, actual, expected, text in after
		]
	print(json.dumps(output))
