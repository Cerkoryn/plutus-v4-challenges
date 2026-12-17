{-# LANGUAGE BangPatterns #-}

-- | Judge-owned check that a value is fully evaluated, independent of any
-- candidate-owned NFData or NoThunks instance.
--
-- Walks the GHC heap graph reachable from a value and counts:
--   * unevaluated closures (thunks, selectors, AP/AP_STACK, etc.)
--   * non-static function closures (which could hide deferred work)
-- Static closures (CAFs, top-level constants/functions) are skipped.
module HeapWalk (unevaluated) where

import GHC.Exts.Heap

-- | Maximum closures inspected per output before giving up.
budget :: Int
budget = 2000000

-- | Returns @Just (thunks, functions)@ reachable from the value, or @Nothing@
-- if the walk exceeded 'budget'.
unevaluated :: a -> IO (Maybe (Int, Int))
unevaluated x = go budget 0 0 [asBox x]
  where
    go :: Int -> Int -> Int -> [Box] -> IO (Maybe (Int, Int))
    go _ !t !f [] = pure (Just (t, f))
    go 0 _ _ _ = pure Nothing
    go n !t !f (b : bs) = do
      c <- getBoxedClosureData b
      case classify c of
        Skip -> go (n - 1) t f bs
        Thunk -> go (n - 1) (t + 1) f bs
        Function -> go (n - 1) t (f + 1) bs
        Follow ps -> go (n - 1) t f (ps ++ bs)

data Kind = Skip | Thunk | Function | Follow [Box]

classify :: Closure -> Kind
classify c = case c of
  IntClosure {} -> Skip
  WordClosure {} -> Skip
  Int64Closure {} -> Skip
  Word64Closure {} -> Skip
  AddrClosure {} -> Skip
  FloatClosure {} -> Skip
  DoubleClosure {} -> Skip
  ArrWordsClosure {} -> Skip
  ConstrClosure {info = i, ptrArgs = ps}
    | tipe i == CONSTR_NOCAF -> Skip
    | otherwise -> Follow ps
  MutArrClosure {mccPayload = ps} -> Follow ps
  SmallMutArrClosure {mccPayload = ps} -> Follow ps
  IndClosure {info = i, indirectee = p}
    | tipe i == IND_STATIC -> Skip
    | otherwise -> Follow [p]
  BlackholeClosure {indirectee = p} -> Follow [p]
  FunClosure {info = i}
    | tipe i == FUN_STATIC -> Skip
    | otherwise -> Function
  PAPClosure {} -> Function
  BCOClosure {} -> Function
  ThunkClosure {info = i}
    | tipe i == THUNK_STATIC -> Skip
    | otherwise -> Thunk
  _ -> Thunk
