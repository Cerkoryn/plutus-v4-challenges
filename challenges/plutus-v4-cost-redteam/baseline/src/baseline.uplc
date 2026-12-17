-- Baseline Plutus V4 / UPLC 1.1.0 program for plutus-v4-cost-redteam.
-- A self-applying tail-recursive countdown loop from 7,000 to 0 returning ().
-- Consumes ~93.5% of maxTxExecutionUnits.memory (~15.4M ExMemory) and ~4.1B ExCPU
-- under semantics G with cost model E, preventing trivial padding gains over a tiny baseline.
(program 1.1.0
  [ [ (lam f [ f f ])
      (lam self
        (lam n
          (force
            [ [ [ (force (builtin ifThenElse))
                  [ [ (builtin equalsInteger) n ] (con integer 0) ] ]
                (delay (con unit ())) ]
              (delay
                [ [ self self ]
                  [ [ (builtin subtractInteger) n ] (con integer 1) ] ]) ]))) ]
    (con integer 7000) ])
