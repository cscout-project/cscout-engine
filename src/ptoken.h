/*
 * (C) Copyright 2001-2027 Diomidis Spinellis
 *
 * This file is part of CScout.
 *
 * CScout is free software: you can redistribute it and/or modify
 * it under the terms of the GNU General Public License as published by
 * the Free Software Foundation, either version 3 of the License, or
 * (at your option) any later version.
 *
 * CScout is distributed in the hope that it will be useful,
 * but WITHOUT ANY WARRANTY; without even the implied warranty of
 * MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
 * GNU General Public License for more details.
 *
 * You should have received a copy of the GNU General Public License
 * along with CScout.  If not, see <http://www.gnu.org/licenses/>.
 *
 *
 * A preprocessor token.
 *
 *
 */

#ifndef PTOKEN_
#define PTOKEN_

#include <iostream>
#include <map>
#include <regex>
#include <string>
#include <deque>
#include <vector>

using namespace std;

#include "cpp.h"
#include "fileid.h"
#include "tokid.h"
#include "token.h"
#include "parse.tab.h"

class Ctoken;
class Macro;

typedef set <Token> HideSet;

class Ptoken : public Token {
private:
	HideSet hideset;	// Hide set used for macro expansions

	// Caller used when registering further macro replacements.
	const Macro *caller_macro = nullptr;
	// All macros whose expansions contributed to this token.
	vector<const Macro *> contributing_macros;
public:
	// Construct it based on the token code and the contents
	Ptoken(int icode, const string& ival)
		: Token(icode, ival) {};
	// Efficient constructor
	Ptoken() : Token() {}
	// Construct it from a CToken
	Ptoken(const Ctoken &t);

	// Copy ctor and assignment to propagate caller and contributing macros
	Ptoken(const Ptoken& other)
	    : Token(other),
	      hideset(other.hideset),
	      caller_macro(other.caller_macro),
	      contributing_macros(other.contributing_macros)
	{}

	Ptoken& operator=(const Ptoken& other) {
		if (this != &other) {
			Token::operator=(other);
			hideset = other.hideset;
			caller_macro = other.caller_macro;
			contributing_macros = other.contributing_macros;
		}
		return *this;
	}

	// Accessor methods
	inline bool hideset_contains(const Ptoken &t) const { return (hideset.find(t) != hideset.end()); }
	inline void hideset_insert(Token t) { hideset.insert(t); }
	inline void hideset_insert(HideSet::const_iterator b, HideSet::const_iterator e) { hideset.insert(b, e); }
	inline const HideSet& get_hideset() const { return (hideset); }

	inline const Macro *get_caller_macro() const {
		return caller_macro;
	}
	inline void set_caller_macro(const Macro *m) { caller_macro = m; }
	const vector<const Macro *> &get_contributing_macros() const { return contributing_macros; }
	inline void add_contributing_macro(const Macro *m) {
		contributing_macros.push_back(m);
	}
	/*
	 * Set the is_cpp_str_val attribute for the macros that were
	 * expanded to yield the stringized or pasted token.
	 */
	void set_cpp_str_val() const;
	// Print it (for debugging)
	friend ostream& operator<<(ostream& o,const Ptoken &t);
	inline friend bool operator ==(const Ptoken& a, const Ptoken& b);
	// Return true if \n or SPACE
	inline bool is_space() const;
};

typedef list<Ptoken> PtokenSequence;

ostream& operator<<(ostream& o,const PtokenSequence &t);

bool operator ==(const Ptoken& a, const Ptoken& b)
{
	return (a.val == b.val);
}

inline bool Ptoken::is_space() const
{
	return (code == SPACE || code == '\n');
}

/*
 * Return true if (conservatively) the passed Ptoken sequence
 * can be a C compile-time integer constant (constant expression).
 * See ISO/IEC 9899:2017 section 6.6.
 * This implementation doesn't support enumeration constants, sizeof,
 * _Alignof_, which can be part of a C compile-time constant.
 * It employs simple heuristics to check the syntax, correctly e.g.
 * returning false for sequences starting with a binary operator. 
 */
template <typename TokenSequence> bool
is_c_const(const TokenSequence& ts)
{
	int bracket_nesting = 0;
	int n_question = 0;
	int n_colon = 0;
	bool post_expr = false;
	static const regex integer_constant(
        R"((0[xX][0-9a-fA-F]+|0[0-7]*|[1-9][0-9]*)([uU](ll|LL|[lL])?|(ll|LL|[lL])[uU]?)?)");

	for (const auto &tok : ts) {
		switch (tok.get_code()) {
		case '(':
			if (post_expr)
				return false;
			post_expr = false;
			bracket_nesting++;
			break;
		case ')':
			if (!post_expr || bracket_nesting == 0)
				return false;
			post_expr = true;
			bracket_nesting--;
			break;
		case PP_NUMBER:
			if (post_expr)
				return false;
			else {
				// Check for valid integer constants
				const auto value = tok.get_val();
				if (!regex_match(value, integer_constant))
					return false;
				post_expr = true;
			}
			break;
		case CHAR_LITERAL:
			if (post_expr)
				return false;
			post_expr = true;
			break;
		case SPACE:
			break;
		// Allowed operators in order of precedence
		case '+': case '-':
			// Both binary and unary, so no check.
			post_expr = false;
			break;
		case '~': case '!':
			// Only unary allowed.
			if (post_expr)
				return false;
			post_expr = false;
			break;
		// Binary versions of above unary: case '+': case '-':
		case '*': case '/': case '%':
		case LEFT_OP: case RIGHT_OP:
		case '<': case '>': case LE_OP: case GE_OP:
		case EQ_OP: case NE_OP:
		case '&':
		case '^':
		case '|':
		case AND_OP:
		case OR_OP:
			// Only binary allowed.
			if (!post_expr)
				return false;
			post_expr = false;
			break;
		/*
		 * Avoid unbalanced elements of ternary operators, as the
		 * following definition in the Linux kernel v6.19 
		 * #define LINE_LINES_POINT0_X 15:0
		 */
		case '?':
			if (!post_expr)
				return false;
			n_question++;
			post_expr = false;
			break;
		case ':':
			if (!post_expr)
				return false;
			n_colon++;
			post_expr = false;
			break;
		default:
			return false;
		}
	}
	return post_expr && bracket_nesting == 0 && n_question == n_colon;
}
#endif /* PTOKEN_ */
