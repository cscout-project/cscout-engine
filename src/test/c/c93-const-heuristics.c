/*
 * Exercise is_c_const through macro definitions and expansions.
 * ACCEPT_* definitions and their expansions are integer constants.
 * REJECT_* definitions are not recognized as integer constants.
 * Invalid replacement lists are deliberately left unexpanded.
 */

/* Integer spellings, including hexadecimal e/E/f/F digits and suffixes. */
#define ACCEPT_ZERO 0
#define ACCEPT_DECIMAL 123
#define ACCEPT_OCTAL 0777
#define ACCEPT_HEX_LOWER 0xdeadbeef
#define ACCEPT_HEX_UPPER 0XDEADBEEF
#define ACCEPT_HEX_EXP_LETTERS 0x1e3
#define ACCEPT_HEX_UNSIGNED 0xffU
#define ACCEPT_HEX_LONG 0xEFl
#define ACCEPT_HEX_ULL 0xFEuLL
#define ACCEPT_UNSIGNED 123u
#define ACCEPT_LONG 123L
#define ACCEPT_UL 123Ul
#define ACCEPT_LL 123ll
#define ACCEPT_ULL 123ULL
#define ACCEPT_REVERSED_SUFFIX 123LLU

/* Character literals, parentheses, whitespace, and unary operators. */
#define ACCEPT_CHAR 'a'
#define ACCEPT_CHAR_ESCAPE '\n'
#define ACCEPT_WIDE_CHAR L'a'
#define ACCEPT_PARENS (1)
#define ACCEPT_NESTED_PARENS (((1)))
#define ACCEPT_SPACE ( 1 /* space */ + 2 )
#define ACCEPT_POSITIVE +1
#define ACCEPT_NEGATIVE -1
#define ACCEPT_COMPLEMENT ~1U
#define ACCEPT_NOT !1
#define ACCEPT_UNARY_CHAIN ! ~ - + 1

/* Every supported binary operator. */
#define ACCEPT_ADD 1 + 2
#define ACCEPT_SUBTRACT 3 - 2
#define ACCEPT_MULTIPLY 2 * 3
#define ACCEPT_DIVIDE 6 / 2
#define ACCEPT_REMAINDER 7 % 3
#define ACCEPT_LEFT_SHIFT 1U << 3
#define ACCEPT_RIGHT_SHIFT 8U >> 2
#define ACCEPT_LESS 1 < 2
#define ACCEPT_GREATER 2 > 1
#define ACCEPT_LESS_EQUAL 1 <= 2
#define ACCEPT_GREATER_EQUAL 2 >= 1
#define ACCEPT_EQUAL 1 == 1
#define ACCEPT_NOT_EQUAL 1 != 2
#define ACCEPT_BIT_AND 3 & 1
#define ACCEPT_BIT_XOR 3 ^ 1
#define ACCEPT_BIT_OR 2 | 1
#define ACCEPT_LOGICAL_AND 1 && 2
#define ACCEPT_LOGICAL_OR 0 || 1
#define ACCEPT_UNARY_AFTER_BINARY 1 + -2 * ~3

/* Complete and nested conditional expressions. */
#define ACCEPT_CONDITIONAL 1 ? 2 : 3
#define ACCEPT_CONDITIONAL_MIDDLE 1 ? 2 ? 3 : 4 : 5
#define ACCEPT_CONDITIONAL_RIGHT 1 ? 2 : 3 ? 4 : 5
#define ACCEPT_CONDITIONAL_PARENS 1 ? (2 + 3) : (4 * 5)

/* Floating constants are outside the integer-constant subset. */
#define REJECT_FLOAT 1.0
#define REJECT_FLOAT_LEADING_DOT .5
#define REJECT_FLOAT_EXPONENT 1e3
#define REJECT_FLOAT_UPPER_EXPONENT 1E3
#define REJECT_FLOAT_SUFFIX 1.f
#define REJECT_HEX_FLOAT 0x1p0
#define REJECT_HEX_FLOAT_UPPER 0X1P0
#define REJECT_HEX_FLOAT_FRACTION 0x1.8p1

/* Missing operands, invalid adjacency, and misplaced operators. */
#define REJECT_EMPTY
#define REJECT_SPACE_ONLY /* no tokens */
#define REJECT_EMPTY_PARENS ()
#define REJECT_OPEN_PAREN (1
#define REJECT_CLOSE_PAREN 1)
#define REJECT_PAREN_ORDER 1)+(2
#define REJECT_ADJACENT_NUMBERS 1 2
#define REJECT_ADJACENT_CHARS 'a' 'b'
#define REJECT_NUMBER_CHAR 1 'a'
#define REJECT_CALL 1(2)
#define REJECT_PARENS_CALL (1)(2)
#define REJECT_BINARY_NOT 1 ! 2
#define REJECT_BINARY_COMPLEMENT 1 ~ 2
#define REJECT_LEADING_MULTIPLY *1
#define REJECT_LEADING_DIVIDE /1
#define REJECT_LEADING_SHIFT <<1
#define REJECT_LEADING_BIT_OR |1
#define REJECT_TRAILING_PLUS 1 +
#define REJECT_TRAILING_MULTIPLY 1 *
#define REJECT_LONE_UNARY !
#define REJECT_TRAILING_UNARY 1 + ~
#define REJECT_TRAILING_QUESTION 1 ?
#define REJECT_TRAILING_COLON 1 ? 2 :
#define REJECT_MISSING_QUESTION 1 : 2
#define REJECT_MISSING_COLON 1 ? 2
#define REJECT_MISSING_CONDITION ? 1 : 2
#define REJECT_MISSING_MIDDLE 1 ? : 2
#define REJECT_FIELD_FRAGMENT 15:0

/* Unsupported tokens and deliberately unsupported constant constructs. */
#define REJECT_STRING "text"
#define REJECT_IDENTIFIER unknown_identifier
#define REJECT_KEYWORD int
#define REJECT_ASSIGNMENT 1 = 2
#define REJECT_COMPOUND_ASSIGNMENT 1 += 2
#define REJECT_INCREMENT ++1
#define REJECT_DECREMENT 1--
#define REJECT_COMMA 1, 2
#define REJECT_SEMICOLON 1;
#define REJECT_BRACKETS [1]
#define REJECT_BRACES {1}
#define REJECT_SIZEOF sizeof(int)
#define REJECT_ALIGNOF _Alignof(int)
#define REJECT_CAST (int)1

/* Identifiers are recognized as constants only after expansion. */
#define EXPAND_ALIAS ACCEPT_HEX_LOWER
#define EXPAND_EXPRESSION (EXPAND_ALIAS | ACCEPT_HEX_UNSIGNED)
#define EXPAND_IDENTITY(x) x

/* Invalud numbers are rejects. */

#define REJECT_INVALID_OCTAL 09
#define REJECT_INVALID_NUMBER 123abc
#define REJECT_MISSING_HEX_DIGITS 0x
/*
 * Known limitations, recorded separately from the supported subset.
 * These spellings and expressions currently pass the heuristic, although
 * they are invalid integer constants or invalid constant expressions.
 */
#define KNOWN_ACCEPT_CONDITIONAL_ORDER 1 : 2 ? 3
#define KNOWN_ACCEPT_CONDITIONAL_DEPTH 1 ? (2 : 3)
#define KNOWN_ACCEPT_DIVISION_BY_ZERO 1 / 0

/* A newline currently makes a valid expansion fail the heuristic. */
#define KNOWN_REJECT_NEWLINE(x) x

void
const_heuristic_uses(void)
{
	unsigned long long accepted[] = {
		ACCEPT_ZERO, ACCEPT_DECIMAL, ACCEPT_OCTAL,
		ACCEPT_HEX_LOWER, ACCEPT_HEX_UPPER, ACCEPT_HEX_EXP_LETTERS,
		ACCEPT_HEX_UNSIGNED, ACCEPT_HEX_LONG, ACCEPT_HEX_ULL,
		ACCEPT_UNSIGNED, ACCEPT_LONG, ACCEPT_UL, ACCEPT_LL,
		ACCEPT_ULL, ACCEPT_REVERSED_SUFFIX,
		ACCEPT_CHAR, ACCEPT_CHAR_ESCAPE, ACCEPT_WIDE_CHAR,
		ACCEPT_PARENS, ACCEPT_NESTED_PARENS, ACCEPT_SPACE,
		ACCEPT_POSITIVE, ACCEPT_NEGATIVE, ACCEPT_COMPLEMENT,
		ACCEPT_NOT, ACCEPT_UNARY_CHAIN,
		ACCEPT_ADD, ACCEPT_SUBTRACT, ACCEPT_MULTIPLY,
		ACCEPT_DIVIDE, ACCEPT_REMAINDER,
		ACCEPT_LEFT_SHIFT, ACCEPT_RIGHT_SHIFT,
		ACCEPT_LESS, ACCEPT_GREATER, ACCEPT_LESS_EQUAL,
		ACCEPT_GREATER_EQUAL, ACCEPT_EQUAL, ACCEPT_NOT_EQUAL,
		ACCEPT_BIT_AND, ACCEPT_BIT_XOR, ACCEPT_BIT_OR,
		ACCEPT_LOGICAL_AND, ACCEPT_LOGICAL_OR,
		ACCEPT_UNARY_AFTER_BINARY,
		ACCEPT_CONDITIONAL, ACCEPT_CONDITIONAL_MIDDLE,
		ACCEPT_CONDITIONAL_RIGHT, ACCEPT_CONDITIONAL_PARENS,
		EXPAND_ALIAS, EXPAND_EXPRESSION, EXPAND_IDENTITY(0xff)
	};
	double rejected_float = REJECT_FLOAT;
	double rejected_hex_float = REJECT_HEX_FLOAT;
	const char *rejected_string = REJECT_STRING;
	unsigned long long multiline = KNOWN_REJECT_NEWLINE(1
		+ 2);
}
