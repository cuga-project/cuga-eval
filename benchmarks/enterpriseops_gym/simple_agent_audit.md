Before you finish, audit your own work. These are the writes you made, in order:

{ledger}

Go through these checks one by one and write down what you find:
1. Request: for each action and each value the request states (also values in passing or in parentheses), which write
   carries it? Is any stated action or value missing from the records?
2. Allowed values: for each argument above that has a list of allowed values, does a word of the request name another
   allowed value than the one you passed?
3. Policy: for each write above, read again the policy sections for that kind of record and action. List each
   condition, each required follow-up step, each fixed, default or derived value and each format or template they
   set. Is each one met by a write above? Is there anything the policy says happens automatically that a tool can do
   and that you did not do?
4. Excess: is there an argument above whose value came from neither the request, the policy nor the data? Is there a
   write that nobody asked for and no rule requires?
5. State: read the records you created or changed once more and compare them, field by field, with what was intended.

Then correct what the audit found, by the smallest change: update the existing record instead of creating another;
restore a value you should not have changed; do the missing step. Do not repeat a write that is already correct. A
message or notification that has a wrong value is corrected with the tool that updates it; never send a second one.
If the audit finds nothing, change nothing.
End with the final summary.
