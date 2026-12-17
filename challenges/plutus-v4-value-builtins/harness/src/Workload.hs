{-# LANGUAGE BangPatterns #-}
{-# LANGUAGE LambdaCase #-}

-- | Deterministic line-based workload loader and operation model for
-- PlutusCore.Value and PlutusCore.Arrays builtins.
--
-- Wire format (UTF-8 lines, '#' comments and blank lines ignored):
--   DEFVAL     <id> <entries>                    entries = 'NONE' or ';' separated c:t=q (c,t hex or '_' for empty bytes)
--   DEFVAL_GEN <id> <nPols> <toksPerPol> <negM>  synthesizes canonical multi-asset Value for scaling probes
--   DEFDATA    <id> <tokens...>                  prefix tree: I <int> | B <hex|_> | M <n> k v ... | L <n> ... | C <tag> <n> ...
--   DEFARR     <id> <items>                      'NONE' or ',' separated hex ByteStrings ('_' = empty bytes)
--   OP         <builtin> <args...>               builtin operations referencing defined ids
--                                                ('multiIndexArrayScattered' builds a GHC.Compact
--                                                scattered index list matching Benchmarks/Arrays.hs)
module Workload
  ( Op (..)
  , LoadedWorkload (..)
  , opName
  , loadWorkload
  , buildSizedValue
  ) where

import Control.DeepSeq (force, rnf)
import Control.Monad (replicateM_)
import Data.Bits (bit, shiftL, shiftR, (.&.), (.|.))
import Data.ByteString (ByteString)
import qualified Data.ByteString as BS
import Data.Char (ord)
import Data.IntMap.Strict (IntMap)
import qualified Data.IntMap.Strict as IntMap
import Data.List (foldl')
import Data.Vector.Strict (Vector)
import qualified Data.Vector.Strict as Vector
import Data.Word (Word64, Word8)
import GHC.Compact (compact, compactAdd, getCompact)

import PlutusCore.Builtin (BuiltinResult (..))
import PlutusCore.Data (Data (..))
import qualified PlutusCore.Value as Value

data Op
  = OpInsertCoin !Value.Value !ByteString !ByteString !Integer
  | OpUnionValue !Value.Value !Value.Value
  | OpUnValueData !Data
  | OpScaleValue !Integer !Value.Value
  | OpKeepPolicies ![ByteString] !Value.Value
  | OpDropPolicies ![ByteString] !Value.Value
  | OpPolicies !Value.Value
  | OpAssetCount !Value.Value
  | OpLookupCoin !ByteString !ByteString !Value.Value
  | OpValueContains !Value.Value !Value.Value
  | OpValueData !Value.Value
  | OpMultiIndexArray !(Vector ByteString) ![Integer]
  | OpAccessors !Value.Value
  | OpValueDataBoundary !Int
  | OpChainNegFilter !Value.Value !ByteString !ByteString !Integer !ByteString
  deriving (Show)

data LoadedWorkload = LoadedWorkload
  { wlOps :: ![Op]
  }

opName :: Op -> String
opName = \case
  OpInsertCoin {} -> "insertCoin"
  OpUnionValue {} -> "unionValue"
  OpUnValueData {} -> "unValueData"
  OpScaleValue {} -> "scaleValue"
  OpKeepPolicies {} -> "keepPolicies"
  OpDropPolicies {} -> "dropPolicies"
  OpPolicies {} -> "policies"
  OpAssetCount {} -> "assetCount"
  OpLookupCoin {} -> "lookupCoin"
  OpValueContains {} -> "valueContains"
  OpValueData {} -> "valueData"
  OpMultiIndexArray {} -> "multiIndexArray"
  OpAccessors {} -> "accessors"
  OpValueDataBoundary {} -> "valueData"
  OpChainNegFilter {} -> "chainNegFilter"

-- | Deterministically build a canonical Value with exact totalSize = n (for 40,000/40,001 boundary).
buildSizedValue :: Int -> Value.Value
buildSizedValue n =
  let step !acc i =
        let p = mkKey4 0x70 (i `div` 250)
            t = mkKey4 0x74 (i `mod` 250)
         in case Value.insertCoin p t 1 acc of
              BuiltinSuccess v' -> v'
              BuiltinSuccessWithLogs _ v' -> v'
              BuiltinFailure _ _ -> acc
   in foldl' step Value.empty [0 .. n - 1]

mkKey4 :: Word8 -> Int -> ByteString
mkKey4 tag i =
  BS.pack
    [ tag
    , fromIntegral ((i `shiftR` 16) .&. 0xff)
    , fromIntegral ((i `shiftR` 8) .&. 0xff)
    , fromIntegral (i .&. 0xff)
    ]

genGridValue :: Int -> Int -> Int -> Either String Value.Value
genGridValue nPols toksPerPol negMod = go Value.empty 0
  where
    total = nPols * toksPerPol
    go !acc idx
      | idx >= total = Right acc
      | otherwise =
          let p = mkKey4 0x67 (idx `div` toksPerPol)
              t = mkKey4 0x6b (idx `mod` toksPerPol)
              q = if negMod > 0 && idx `mod` negMod == 0 then -(toInteger idx + 1) else toInteger idx + 1
           in case Value.insertCoin p t q acc of
                BuiltinSuccess v' -> go v' (idx + 1)
                BuiltinSuccessWithLogs _ v' -> go v' (idx + 1)
                BuiltinFailure _ _ -> Left "DEFVAL_GEN insertCoin failed"

-- | Internal parsed operation before IO materialization of scattered compact lists.
data ParsedOp
  = PlainOp !Op
  | ScatteredArrayOp !(Vector ByteString) ![Integer]

loadWorkload :: FilePath -> IO LoadedWorkload
loadWorkload path = do
  raw <- readFile path
  case parseLines (lines raw) IntMap.empty IntMap.empty IntMap.empty [] of
    Left err -> fail ("workload parse error: " <> err)
    Right parsed -> do
      ops <- mapM materializeOp parsed
      pure $! LoadedWorkload (forceOps ops)

materializeOp :: ParsedOp -> IO Op
materializeOp (PlainOp op) = pure op
materializeOp (ScatteredArrayOp arr idxs) = do
  let seed0 = fromIntegral (length idxs * 131 + Vector.length arr * 17) :: Word64
  scattered <- mkScatteredList (deterministicGapWidths seed0) idxs
  pure (OpMultiIndexArray arr scattered)

-- | Mirror upstream Benchmarks/Arrays.hs Note [Scattered index lists]:
-- interleave index cons cells with variable-stride 256-byte spacer Integers inside
-- a GHC.Compact region so major GC preserves the layout and hardware prefetchers
-- cannot lock onto a constant stride.
mkScatteredList :: [Int] -> [Integer] -> IO [Integer]
mkScatteredList gapWidths values = do
  region <- compact ()
  let go _ acc [] = pure acc
      go (width : widths) acc (v : vs) = do
        replicateM_ width (compactAdd region spacer)
        acc' <- getCompact <$> compactAdd region (v : acc)
        go widths acc' vs
      go [] acc _ = pure acc
  go gapWidths [] (reverse values)
  where
    spacer = bit 2048 :: Integer

-- | Deterministic variable gap widths in [2..30] (mean 16 -> ~4 KiB/gap), no RNG package needed.
deterministicGapWidths :: Word64 -> [Int]
deterministicGapWidths = go
  where
    go !s =
      let !s' = s * 6364136223846793005 + 1442695040888963407
          !w = 2 + fromIntegral ((s' `shiftR` 33) `mod` 29)
       in w : go s'

forceOps :: [Op] -> [Op]
forceOps ops = foldl' (\acc op -> seqOp op `seq` acc) ops ops
  where
    seqOp = \case
      OpInsertCoin v c t q -> rnf v `seq` rnf c `seq` rnf t `seq` rnf q
      OpUnionValue a b -> rnf a `seq` rnf b
      OpUnValueData d -> rnf d
      OpScaleValue s v -> rnf s `seq` rnf v
      OpKeepPolicies ps v -> rnf ps `seq` rnf v
      OpDropPolicies ps v -> rnf ps `seq` rnf v
      OpPolicies v -> rnf v
      OpAssetCount v -> rnf v
      OpLookupCoin c t v -> rnf c `seq` rnf t `seq` rnf v
      OpValueContains a b -> rnf a `seq` rnf b
      OpValueData v -> rnf v
      OpMultiIndexArray arr is -> Vector.length arr `seq` rnf is
      OpAccessors v -> rnf v
      OpValueDataBoundary n -> n `seq` ()
      OpChainNegFilter v c t q p -> rnf v `seq` rnf c `seq` rnf t `seq` rnf q `seq` rnf p

parseLines
  :: [String]
  -> IntMap Value.Value
  -> IntMap Data
  -> IntMap (Vector ByteString)
  -> [ParsedOp]
  -> Either String [ParsedOp]
parseLines [] _ _ _ acc = Right (reverse acc)
parseLines (ln : rest) vals datas arrs acc =
  case words ln of
    [] -> parseLines rest vals datas arrs acc
    (('#' : _) : _) -> parseLines rest vals datas arrs acc
    ("DEFVAL" : sid : spec : []) -> do
      vid <- parseInt sid
      v <- parseValueSpec spec
      parseLines rest (IntMap.insert vid (force v) vals) datas arrs acc
    ("DEFVAL_GEN" : sid : snp : snt : sne : []) -> do
      vid <- parseInt sid
      np <- parseInt snp
      nt <- parseInt snt
      ne <- parseInt sne
      v <- genGridValue np nt ne
      parseLines rest (IntMap.insert vid (force v) vals) datas arrs acc
    ("DEFDATA" : sid : toks) -> do
      did <- parseInt sid
      (d, leftover) <- parseData toks
      if null leftover
        then parseLines rest vals (IntMap.insert did (force d) datas) arrs acc
        else Left ("trailing DEFDATA tokens for id " <> sid)
    ("DEFARR" : sid : spec : []) -> do
      aid <- parseInt sid
      items <- parseHexList spec
      let !vec = Vector.fromList items
      parseLines rest vals datas (IntMap.insert aid vec arrs) acc
    ("OP" : kind : args) -> do
      op <- parseOp vals datas arrs kind args
      parseLines rest vals datas arrs (op : acc)
    _ -> Left ("unrecognised line: " <> take 80 ln)

parseOp
  :: IntMap Value.Value
  -> IntMap Data
  -> IntMap (Vector ByteString)
  -> String
  -> [String]
  -> Either String ParsedOp
parseOp vals datas arrs kind args = case (kind, args) of
  ("insertCoin", [sv, sc, st, sq]) ->
    PlainOp <$> (OpInsertCoin <$> getVal sv <*> decodeHex sc <*> decodeHex st <*> parseInteger sq)
  ("unionValue", [sa, sb]) ->
    PlainOp <$> (OpUnionValue <$> getVal sa <*> getVal sb)
  ("unValueData", [sd]) ->
    PlainOp <$> (OpUnValueData <$> getData sd)
  ("scaleValue", [ss, sv]) ->
    PlainOp <$> (OpScaleValue <$> parseInteger ss <*> getVal sv)
  ("keepPolicies", [sv, sps]) ->
    PlainOp <$> (flip OpKeepPolicies <$> getVal sv <*> parseHexList sps)
  ("dropPolicies", [sv, sps]) ->
    PlainOp <$> (flip OpDropPolicies <$> getVal sv <*> parseHexList sps)
  ("policies", [sv]) ->
    PlainOp <$> (OpPolicies <$> getVal sv)
  ("assetCount", [sv]) ->
    PlainOp <$> (OpAssetCount <$> getVal sv)
  ("lookupCoin", [sv, sc, st]) -> do
    v <- getVal sv
    c <- decodeHex sc
    t <- decodeHex st
    pure (PlainOp (OpLookupCoin c t v))
  ("valueContains", [sa, sb]) ->
    PlainOp <$> (OpValueContains <$> getVal sa <*> getVal sb)
  ("valueData", [sv]) ->
    PlainOp <$> (OpValueData <$> getVal sv)
  ("multiIndexArray", [sa, sis]) ->
    PlainOp <$> (OpMultiIndexArray <$> getArr sa <*> parseIntList sis)
  ("multiIndexArrayScattered", [sa, sis]) ->
    ScatteredArrayOp <$> getArr sa <*> parseIntList sis
  ("accessors", [sv]) ->
    PlainOp <$> (OpAccessors <$> getVal sv)
  ("valueDataBoundary", [sn]) ->
    PlainOp <$> (OpValueDataBoundary <$> parseInt sn)
  ("chainNegFilter", [sv, sc, st, sq, sp]) ->
    PlainOp <$> (OpChainNegFilter <$> getVal sv <*> decodeHex sc <*> decodeHex st <*> parseInteger sq <*> decodeHex sp)
  _ -> Left ("invalid OP " <> kind <> " args=" <> show args)
  where
    getVal s = do
      i <- parseInt s
      maybe (Left ("unknown DEFVAL id " <> s)) Right (IntMap.lookup i vals)
    getData s = do
      i <- parseInt s
      maybe (Left ("unknown DEFDATA id " <> s)) Right (IntMap.lookup i datas)
    getArr s = do
      i <- parseInt s
      maybe (Left ("unknown DEFARR id " <> s)) Right (IntMap.lookup i arrs)

parseValueSpec :: String -> Either String Value.Value
parseValueSpec "NONE" = Right Value.empty
parseValueSpec spec = do
  triples <- mapM parseTriple (splitOn ';' spec)
  foldMValue Value.empty triples
  where
    parseTriple entry =
      case break (== '=') entry of
        (ct, '=' : sq) ->
          case break (== ':') ct of
            (sc, ':' : st) -> (,,) <$> decodeHex sc <*> decodeHex st <*> parseInteger sq
            _ -> Left ("malformed DEFVAL key pair: " <> entry)
        _ -> Left ("malformed DEFVAL entry: " <> entry)

    foldMValue !acc [] = Right acc
    foldMValue !acc ((c, t, q) : xs) =
      case Value.insertCoin c t q acc of
        BuiltinSuccess v' -> foldMValue v' xs
        BuiltinSuccessWithLogs _ v' -> foldMValue v' xs
        BuiltinFailure _ _ -> Left "DEFVAL insertCoin failed"

parseData :: [String] -> Either String (Data, [String])
parseData [] = Left "unexpected end of DEFDATA"
parseData ("I" : n : rest) = do
  i <- parseInteger n
  Right (I i, rest)
parseData ("B" : h : rest) = do
  bs <- decodeHex h
  Right (B bs, rest)
parseData ("M" : sn : rest) = do
  n <- parseInt sn
  (pairs, rest') <- parsePairs n rest
  Right (Map pairs, rest')
parseData ("L" : sn : rest) = do
  n <- parseInt sn
  (elems, rest') <- parseElems n rest
  Right (List elems, rest')
parseData ("C" : stag : sn : rest) = do
  tag <- parseInteger stag
  n <- parseInt sn
  (elems, rest') <- parseElems n rest
  Right (Constr tag elems, rest')
parseData (tok : _) = Left ("unknown Data tag: " <> tok)

parsePairs :: Int -> [String] -> Either String ([(Data, Data)], [String])
parsePairs 0 toks = Right ([], toks)
parsePairs n toks = do
  (k', t1) <- parseData toks
  (v', t2) <- parseData t1
  (rest, t3) <- parsePairs (n - 1) t2
  Right ((k', v') : rest, t3)

parseElems :: Int -> [String] -> Either String ([Data], [String])
parseElems 0 toks = Right ([], toks)
parseElems n toks = do
  (x, t1) <- parseData toks
  (xs, t2) <- parseElems (n - 1) t1
  Right (x : xs, t2)

-- | 'NONE' = empty list; '_' = singleton list containing empty ByteString.
parseHexList :: String -> Either String [ByteString]
parseHexList "NONE" = Right []
parseHexList s = mapM decodeHex (splitOn ',' s)

parseIntList :: String -> Either String [Integer]
parseIntList "NONE" = Right []
parseIntList s = mapM parseInteger (splitOn ',' s)

parseInt :: String -> Either String Int
parseInt s = case reads s of
  [(x, "")] -> Right x
  _ -> Left ("invalid Int: " <> s)

parseInteger :: String -> Either String Integer
parseInteger s = case reads s of
  [(x, "")] -> Right x
  _ -> Left ("invalid Integer: " <> s)

splitOn :: Char -> String -> [String]
splitOn _ "" = []
splitOn sep s =
  let (a, b) = break (== sep) s
   in a : case b of
        [] -> []
        (_ : rest) -> splitOn sep rest

decodeHex :: String -> Either String ByteString
decodeHex "_" = Right BS.empty
decodeHex s = BS.pack <$> go s
  where
    go [] = Right []
    go [_] = Left ("odd-length hex string: " <> s)
    go (a : b : cs) = do
      hi <- hexNib a
      lo <- hexNib b
      rest <- go cs
      Right ((shiftL hi 4 .|. lo) : rest)

hexNib :: Char -> Either String Word8
hexNib c
  | c >= '0' && c <= '9' = Right (fromIntegral (ord c - ord '0'))
  | c >= 'a' && c <= 'f' = Right (fromIntegral (ord c - ord 'a' + 10))
  | c >= 'A' && c <= 'F' = Right (fromIntegral (ord c - ord 'A' + 10))
  | otherwise = Left ("invalid hex char: " <> [c])
